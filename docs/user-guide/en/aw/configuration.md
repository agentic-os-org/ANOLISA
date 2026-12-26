# Configuration and launch

[中文版](../../zh/aw/configuration.md)

`aw.yaml` declares Agent targets, Providers, and Hook rules.
Complete [Quickstart](index.md) and [Installation](installation.md) first; the commands below reuse `AW_HOME`, `AW_PREFIX`, `AW_EXTENSION_PREFIX`, and `AW_QODER`.

## Choose a policy format and enforcement mode

| Choice | Option | When to use |
| --- | --- | --- |
| Format | **`aw/v1alpha2` short policy** (`--short`) | Recommended for standard policies. Writes capability intent in `aw.yaml` and stores paths in `aw.deployment.json`. |
| Format | `aw/v1alpha1` full configuration | Needed for custom `match.tools`, custom Provider transports, or per-event steps. |
| Mode | `enforce` | Block the tool call or withhold output if the check finds a violation or fails. |
| Mode | `best_effort` | Apply the capability when available; deliver the original value if the check fails. |

## Choose capabilities

Install the target Provider first, then set `AW_TEMPLATE_DIR` to the absolute `templates/` directory inside its unpacked archive.

### Use the Provider capability policy

Generate an `aw/v1alpha2` short capability policy that enforces Shell command scanning and compresses supported tool outputs after installing both `sec-core` and `Tokenless` Providers into `$AW_EXTENSION_PREFIX` and preparing `agent-sec-core`.

1. Export the Provider extension prefix and executable paths, then run `aw config init --short` into a dedicated `combined.yaml` (keeping it separate from Quickstart's empty `aw.yaml` so initialization never collides with an existing file). If `aw config init` exits nonzero (for example, `File exists`), stop and resolve the error before continuing.

   ```bash
   export AW_EXTENSION_PREFIX="${AW_EXTENSION_PREFIX:-$HOME/.local/lib/aw/extensions}"
   export AW_QODER="$(command -v qodercli)"
   export AW_SEC_CORE_CLI="$(command -v agent-sec-cli)"
   export AW_TOKENLESS_CLI="$(command -v tokenless)"
   export AW_SEC_CORE_SOCKET="/run/agent-sec-core/daemon.sock"
   aw config init --prefix "$AW_EXTENSION_PREFIX" \
     --config "$AW_HOME/combined.yaml" --state-dir "$AW_HOME/combined-state" \
     --qoder "$AW_QODER" --short \
     --template "$AW_TEMPLATE_DIR/sec-core-tokenless.json" \
     --template-var "PROVIDERS_DIR=$AW_EXTENSION_PREFIX/libexec/aw/providers" \
     --template-var "SEC_CORE_CLI=$AW_SEC_CORE_CLI" \
     --template-var "TOKENLESS_CLI=$AW_TOKENLESS_CLI" \
     --template-var "SOCKET=$AW_SEC_CORE_SOCKET"
   ```

   `aw config init --short` writes capability intent to `$AW_HOME/combined.yaml` and target/Provider bindings to `$AW_HOME/combined.deployment.json` beside it:

   ```yaml
   apiVersion: aw/v1alpha2
   providers:
     sec-core:
       shell_scan: enforce
     tokenless:
       tool_output_compression: best_effort
   ```

2. Validate the policy and inspect the effective Qoder Hooks before launching.

   ```bash
   aw config validate --config "$AW_HOME/combined.yaml"
   aw config show --config "$AW_HOME/combined.yaml" --agent qoder
   ```

3. Confirm that `aw config validate` prints `configuration valid`, and confirm that `aw config show` lists active `scan_code` and `post_tool` operations with nonempty `provider_versions` (not an empty `hooks: []`).

4. Launch Qoder with the verified policy, and stop its service with the same config when finished.

   ```bash
   cd "$AW_HOME/workspace"
   aw run --config "$AW_HOME/combined.yaml" --agent qoder
   aw service stop --config "$AW_HOME/combined.yaml"
   ```

This short policy enforces Shell scanning (blocking on violations or check failures) and compresses supported tool outputs on a best-effort basis; it does not enable Tokenless command rewriting or retry suggestions.

Use different filename stems for policies in the same directory. For example, `aw.yaml` and `aw.yml` both use `aw.deployment.json`. AW checks the filename recorded in a generated binding. If initialization leaves a policy after a binding conflict, inspect both files. Move the retained policy aside before you retry with a different stem.

Keep `combined.deployment.json` private and regenerate it when target or Provider paths change. Pass `--binding FILE` to use a nonstandard binding path. You can also add an optional `hooks` map in `combined.yaml` to run a local command or a bound Provider operation on a specific event.

Additional short-policy capabilities:

- **Mask output before compression.** You can enable both capabilities on one target.
  Under `providers`, put `sec-core` before `tokenless`. Enable `tool_output_mask` under `sec-core` and `tool_output_compression: best_effort` under `tokenless`.
  In step 3, check that `aw config show` lists `scan_tool_output` before `post_tool`.
  If an `enforce` masking check fails, AW withholds the output and skips compression.
  If compression skips the tool or has a recoverable Provider failure, AW keeps the masked output.
- **Qoder SDK `qoder-public-hooks` output masking**: Set `providers.sec-core.tool_output_mask: best_effort`. AW masks supported success output and [foreground Bash errors](../../../developer-guide/en/aw/deployment/native-sdk.md#configuration-driven-qoder-integration) starting with `Exit code N`. If the Worker clips diagnostics or a check fails, `best_effort` can pass the original output. When masking is the only policy, the descriptor selects `native_fallback`; `aw config descriptor` rejects `tool_output_mask: enforce` because this profile cannot withhold failed results.
- **Per-call shell approval with Ask**: After installing the [Ask Provider](../../../../providers/ask/README.md) and registering an approval callback, set `providers.ask.shell_approval: enforce`. Remove the `ask` entry to disable it and [apply the update between sessions](../../../developer-guide/en/aw/deployment/policy-updates.md).

### Exclude a tool from one capability

Use this short policy to review a proposed exception for signed download URLs on Qoder.
Replace `mcp_download` with the exact native tool name.

```yaml
apiVersion: aw/v1alpha2
providers:
  sec-core:
    shell_scan: enforce
    session_dir_isolation: enforce
    tool_output_mask:
      mode: enforce
      exclude_tools: ["native:qoder:mcp_download"]
```

Run `aw config show` as in step 2. Check that only the masking step has
`match.exclude_tools`. In the Rust Host matcher, this step skips the download tool.
The exception would leave all secrets in its output visible. Other tools still match
the masking step. Both pre-tool checks keep their original scope.

Use this option for offline checks only. `aw config validate` checks the configuration.
`aw plan` includes each applicable exception in the step plan. The current local
guards and startup rules cannot apply these exceptions. AW rejects launch, process
attachment and descriptor compilation for affected targets.

Use a nonempty list of distinct, case-sensitive selectors. Specify `bash`, `file_read`,
`file_write`, or `native:<adapter>:<name>` for a configured adapter. Wildcards are invalid.
The capability must select all tools and bind only to `tool.before` or `tool.after`.
In a full configuration, set `match.exclude_tools` on a structured step.
Omit `match.tools` on that step and its event.

### Use explicit `aw/v1alpha1` templates

If you need explicit `aw/v1alpha1` steps instead of `--short`, omit `--short` and select a template:

| Goal | `aw config init` option | Guide |
| --- | --- | --- |
| Launch an Agent (empty policy) | No template | [Installation](installation.md) |
| Compress tool output | `--template "$AW_TEMPLATE_DIR/tokenless.json"` | [Tokenless](tokenless.md) |
| Check tool commands | `--template "$AW_TEMPLATE_DIR/sec-core.json"` | [Security](security.md) |
| Enable both | `--template "$AW_TEMPLATE_DIR/sec-core-tokenless.json"` | [Tokenless](tokenless.md) · [Security](security.md) |

Template behavior for Qoder and OpenClaw:

- **OpenClaw only**: Use `tokenless-openclaw.json` or `sec-core-tokenless-openclaw.json`.
- **Qoder + OpenClaw (`tokenless.json`)**: Rewrites Qoder commands in place and gives OpenClaw a block-and-retry suggestion.
- **Qoder + OpenClaw (`sec-core-tokenless.json`)**: Scans both Shell tools before execution while keeping the per-Agent Tokenless behavior above.
- **Qoder + OpenClaw (`sec-core-tokenless-openclaw.json`)**: Scans both Shell tools and uses block-and-retry for both Agents.

Pass `--prefix` with the Provider installation prefix and supply backend paths, sockets, and checksums via `--template-var`.
`PROVIDERS_DIR` selects installed Provider binaries independently of the AW CLI prefix. For namespaced or relocated data installs, also pass `--template-var "CAPABILITIES_DIR=/absolute/path/to/aw/providers"`.
`--provider` accepts only `none` or `command`. The generator supports Qoder and OpenClaw; see [integration guides](../../../developer-guide/en/aw/native-agents.md) for SDK applications and other Agents.

## Edit configuration

> [!WARNING]
> Exit every Agent using `$AW_HOME/aw.yaml` and stop the local service before editing. AW does not expand shell variables such as `$HOME` in YAML; write real absolute paths. Keep `aw.yaml` and its parent directory owned by your user and non-writable by others.

1. Stop the service, back up the current file, and inspect the active configuration.

   ```bash
   aw service stop --config "$AW_HOME/aw.yaml"
   cp "$AW_HOME/aw.yaml" "$AW_HOME/aw.yaml.bak"
   aw config show --config "$AW_HOME/aw.yaml"
   ```

   `aw config show` prints private configuration values; review output before sharing it.

2. Edit `$AW_HOME/aw.yaml`.
3. Validate the updated file and restart your Agent.

   ```bash
   aw config validate --config "$AW_HOME/aw.yaml"
   cd "$AW_HOME/workspace"
   aw run --config "$AW_HOME/aw.yaml" --agent qoder
   ```

4. Confirm that validation prints `configuration valid` and verify the rule with a real tool call.
5. To roll back, exit the Agent, stop the service, restore `$AW_HOME/aw.yaml.bak` over `$AW_HOME/aw.yaml`, and relaunch.

### Share the Agent process identity

For a trusted Provider that supports [root process identity](../../../developer-guide/en/aw/providers/protocol.md#root-process-identity), set `include_process_identity: true` under `spec.providers.<name>` in the full configuration. The Provider can then receive the verified root PID, start time, PID namespace and boot ID. Remove this setting to stop sharing the reference.

## Select tools for a Hook step

Add `match` to a step in `tool.before.steps` or `tool.after.steps` to narrow which tools run that step. For example, to target Shell tools across both Qoder and OpenClaw:

```yaml
match:
  tools: ["native:qoder:Bash", "native:openclaw:exec"]
```

Both event-level and step-level `match` selectors must succeed. Omitting `match` selects all tools.
Native tool names are case-sensitive; scanning an additional tool also requires a matching [Provider input mapping](../../../developer-guide/en/aw/providers/sec-core.md#configure-a-provider). See the [configuration reference](../../../developer-guide/en/aw/configuration.md) for full selector syntax.

## Select targets for a Hook

When `spec.agents` declares multiple targets (such as `qoder` and `qwenpaw`), restrict an event with `match.agents`:

```yaml
session.start:
  enabled: true
  match: { agents: [qoder] }
  steps: []
```

To share an event across QwenPaw, Qoder SDK, Pi, DeepSeek Harness, Codex, and Hermes, omit `match.agents`. This step calls the `record` operation of a Provider named `audit` at each Adapter's [session boundary](capabilities.md):

```yaml
session.start:
  enabled: true
  steps:
    - id: record
      provider: audit
      operation: record
      effects: [observe]
      on_error: report
```

## Choose an Agent

`--agent` selects a target name declared in `spec.agents`. Arguments after `--` pass directly to the native Agent executable:

```bash
aw run --config "$AW_HOME/aw.yaml" --agent qoder -- -p 'Read the current directory with a tool.'
```

### OpenClaw

Prerequisites: initialized OpenClaw profile (verified baseline: `2026.9.6`; other versions must provide the same native plugin interface). Stop any running Gateway using that profile before starting AW.

1. Set absolute paths to your Node binary, OpenClaw entry script, config, and state directory, then initialize and launch.

   ```bash
   export AW_NODE=/absolute/path/to/node
   export AW_OPENCLAW=/absolute/path/to/openclaw.mjs
   export AW_OPENCLAW_CONFIG=/absolute/path/to/openclaw.json
   export AW_OPENCLAW_STATE=/absolute/path/to/openclaw-state
   aw config init --prefix "$AW_PREFIX" \
     --config "$AW_HOME/openclaw.yaml" --state-dir "$AW_HOME/openclaw-aw-state" \
     --node "$AW_NODE" --openclaw "$AW_OPENCLAW"
   aw run --config "$AW_HOME/openclaw.yaml" --agent openclaw \
     --native-settings "$AW_OPENCLAW_CONFIG" --native-state-dir "$AW_OPENCLAW_STATE"
   ```

2. Wait for `AW openclaw native hooks ready`, then connect a client to that Gateway (`agent --local` bypasses the Gateway).

Add one of the OpenClaw templates from [Choose capabilities](#choose-capabilities) to enable security or compression.

### QwenPaw

Configure an App/API target using your initialized `QWENPAW_WORKING_DIR` following the [QwenPaw integration guide](../../../developer-guide/en/aw/agents/qwenpaw.md).
Each AW launch installs an isolated temporary plugin while preserving existing plugin settings, `config.json`, and dynamic MCP updates. Native permissions still apply to unselected tools.

### DeepSeek Harness

Follow the [headless DSH integration guide](../../../developer-guide/en/aw/agents/deepseek-harness.md) for verified versions, `aw run` commands, and `sec-core` policies.

## Pin application tool functions

For an `adapter: sdk` target, list custom JSON instrumentation profiles under `spec.agents.<target>.sdk.profile_files`.

Requirements for each profile file:
- Absolute path with no symlinks, owned by the user running AW, mode `0400` or `0600`, size `<= 1 MiB` (the complete generated bootstrap is also capped at `1 MiB`).
- Lowercase SHA-256 of the complete file (including whitespace).
- File remains readable by both CLI and Service for later admissions.

```yaml
sdk:
  profile_files:
    - path: /opt/app/profiles/tools.json
      sha256: "<output of sha256sum for tools.json>"
```

Inside the profile, set `origin: custom` and pin each function with `code_sha256`.
One target accepts up to 16 builtin and custom profiles combined (all sharing one runtime, with unique IDs and functions). See [SDK deployment](../../../developer-guide/en/aw/deployment/native-sdk.md#custom-function-fingerprints) for fingerprint commands and startup checks.

For built-in framework targets, the Rust resolver can also plan pinned application
functions alongside native hooks. Use a constant such as `"tool_name": {"const": "app.read"}`
on an application-owned function. Reserve the `app.` prefix for those functions.
Use only `tool.before` and `tool.after` with control authority.
Give each function a unique tool name across all profiles for the target.
Declare all phases and effects that mandatory steps require on that function.
Native client packages and functions are reserved.

If a function lacks a phase or effect for a `best_effort` step, `aw plan` keeps
the supported steps for that function. If the step still applies to other tools,
the report lists the function's tool name in `unavailable_application_tools`.
If AW skips the entire step, the report lists its ID in `unavailable_optional_steps`.

Use this combination for offline checks only. `aw config validate` checks declarations.
`aw plan` reads the pinned profiles and checks phase ownership against the supplied
sources. The runtime cannot yet install and verify both sets of hooks. AW rejects
launch, process attachment and descriptor compilation for these hybrid targets.

## Custom rules and service deployment

- If `aw config validate` reports a [daemon path error](../../../developer-guide/en/aw/configuration.md#document-fields), correct the indicated path or set it to `auto`.
- To check a Shell command before it runs, add a `command` entry to `hooks.tool.before` in your `aw/v1alpha2` policy. Use an absolute executable path, `tools: [shell]` and `mode: enforce`. Set `timeout_ms` to an integer from 1 to 55000 (default 1000).
  By default, print a JSON boolean and exit with code 0. To pass silently or explain a denial, set `reply: decision` on the command entry. Then exit with code 0 and empty stdout to continue native checks. To block, print `{"decision":"block","reason":"Command denied"}` and exit with code 0, or leave stdout empty and exit with code 2. With exit code 2, AW shows the caller the reason from stderr.
  A timeout or invalid reply blocks the call in `enforce` mode. With `best_effort`, AW reports the failure and leaves the native decision intact. See [command Hook replies](../../../developer-guide/en/aw/configuration.md#command-hook-replies).
- For resident services, see [Policy updates](../../../developer-guide/en/aw/deployment/policy-updates.md), [External process attachment](../../../developer-guide/en/aw/deployment/process-attach.md), and [Shutdown and concurrency](../../../developer-guide/en/aw/deployment/lifecycle.md).

## Record native configuration sources

Applications using the shared native-loader API can record native configuration references beside AW policy without moving the original files.
Built-in `aw run` Adapters still select native sources through their existing CLI flags; declaring a reference alone does not load it or activate coverage.

1. Write a private mode `600` source definition, register it for `qoder`, and inspect recorded sources.

   ```bash
   cat > "$AW_HOME/native-source.json" <<'JSON'
   {"id":"project","kind":"file","scope":"project","reference":"./native.yaml"}
   JSON
   chmod 600 "$AW_HOME/native-source.json"
   aw config add-native-source --config "$AW_HOME/aw.yaml" --agent qoder \
     --definition "$AW_HOME/native-source.json"
   aw config native-sources --config "$AW_HOME/aw.yaml" --agent qoder
   ```

2. Confirm that `aw config native-sources` prints `declared_not_loaded` / `not_admitted` with the source index and category (no native contents or credentials appear).

3. Remove the reference without deleting the original native file when finished.

   ```bash
   aw config remove-native-source --config "$AW_HOME/aw.yaml" --agent qoder --id project
   ```

See the [editor and loader reference](../../../developer-guide/en/aw/reference/configuration-editor.md#native-source-references) for source fields, atomic editing, and admission states.
