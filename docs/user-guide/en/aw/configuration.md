# Configuration and launch

[中文版](../../zh/aw/configuration.md)

`aw.yaml` holds Agent entrypoints, Providers and tool rules. Complete [Quickstart](index.md) first; this page reuses `AW_HOME`, `AW_PREFIX` and `AW_QODER`.

## Pin application tool functions

For an `adapter: sdk` target, declare each custom JSON instrumentation profile
under `spec.agents.<target>.sdk.profile_files`. Supply an absolute path without
symlinks and the lowercase SHA-256 of the complete file, including whitespace.
Keep the regular file at mode `0400` or `0600`, owned by the user running AW,
and at most 1 MiB. The complete generated bootstrap also has a 1 MiB limit.
Keep the file available to the CLI and Service for later admissions.

```yaml
sdk:
  profile_files:
    - path: /opt/app/profiles/tools.json
      sha256: "<output of sha256sum for tools.json>"
```

Set `origin: custom` in the profile and pin each declared function with
`code_sha256`. A target accepts up to 16 builtin and custom profiles combined,
all for one runtime, with distinct IDs and functions. Native framework targets
retain their own tool hooks. See [SDK deployment](../../../developer-guide/en/aw/deployment/native-sdk.md#custom-function-fingerprints)
for the fingerprint commands and startup checks.

## Choose capabilities

Install the selected Provider first. Set `AW_TEMPLATE_DIR` to its unpacked
archive's absolute `templates/` directory, then choose a template for `aw config init`.

| Goal | Options | Steps |
| --- | --- | --- |
| Launch an Agent | No template | [Installation](installation.md) |
| Compress tool output | `--template "$AW_TEMPLATE_DIR/tokenless.json"` | [Tokenless](tokenless.md) |
| Check tool commands | `--template "$AW_TEMPLATE_DIR/sec-core.json"` | [Security](security.md) |
| Enable both | `--template "$AW_TEMPLATE_DIR/sec-core-tokenless.json"` | [Tokenless](tokenless.md) and [security](security.md) |

For OpenClaw alone, use `tokenless-openclaw.json` or
`sec-core-tokenless-openclaw.json`. With both Qoder and OpenClaw in one
configuration, `tokenless.json` rewrites Qoder commands in the same call and
gives OpenClaw a block-and-retry suggestion. Add sec-core with
`sec-core-tokenless.json` to scan both Shell tools before execution.
`sec-core-tokenless-openclaw.json` scans both tools and uses block-and-retry
for both Agents.

For Provider configuration, use its actual installation prefix in `--prefix`.
Supply the backend paths, socket and RTK checksum using the `--template-var`
arguments shown in those guides. `PROVIDERS_DIR` selects the installed Provider
programs, independently of the AW CLI prefix. `--provider` accepts only `none`
or `command`. The generator supports Qoder and OpenClaw; see [integration guides](../../../developer-guide/en/aw/native-agents.md) for SDK applications and other Agents.

For a namespaced or relocated data installation, pass `--template-var "CAPABILITIES_DIR=/absolute/path/to/aw/providers"` with the directory containing the Provider manifest subdirectories.

### Use the Provider capability policy

After installing both Providers and preparing sec-core, add `--short` to the
combined-template initialization. This opt-in mode writes only capability intent
to `aw.yaml`; target and Provider locations live in the generated
`aw.deployment.json` beside it.

```bash
export AW_QODER="$(command -v qodercli)"
export AW_SEC_CORE_CLI="$(command -v agent-sec-cli)"
export AW_TOKENLESS_CLI="$(command -v tokenless)"
export AW_SEC_CORE_SOCKET="/run/agent-sec-core/daemon.sock"
aw config init --prefix "$AW_PREFIX" \
  --config "$AW_HOME/aw.yaml" --state-dir "$AW_HOME/state" \
  --qoder "$AW_QODER" --short \
  --template "$AW_TEMPLATE_DIR/sec-core-tokenless.json" \
  --template-var "PROVIDERS_DIR=$AW_PREFIX/libexec/aw/providers" \
  --template-var "SEC_CORE_CLI=$AW_SEC_CORE_CLI" \
  --template-var "TOKENLESS_CLI=$AW_TOKENLESS_CLI" \
  --template-var "SOCKET=$AW_SEC_CORE_SOCKET"
```

The resulting user policy is:

```yaml
apiVersion: aw/v1alpha2
providers:
  sec-core:
    shell_scan: enforce
  tokenless:
    tool_output_compression: best_effort
```

Validate, inspect the Qoder-effective policy and launch with the same file:

```bash
aw config validate --config "$AW_HOME/aw.yaml"
aw config show --config "$AW_HOME/aw.yaml" --agent qoder
cd "$AW_HOME/workspace"
aw run --config "$AW_HOME/aw.yaml" --agent qoder
```

This policy scans supported Shell commands with required failure blocking and
compresses adoptable tool output on a best-effort basis. It does not enable
Tokenless command rewriting or retry suggestions. Keep `aw.deployment.json`
private and regenerate it when target or Provider installations change. Use
`--binding FILE` for a nonstandard binding location. Add an optional `hooks` map to run a local command or a bound Provider operation at a selected event.

For the Qoder SDK `qoder-public-hooks` profile, use `providers.sec-core.tool_output_mask: best_effort`. AW can mask supported success output and [foreground Bash errors](../../../developer-guide/en/aw/deployment/native-sdk.md#configuration-driven-qoder-integration) starting with `Exit code N`. If the Worker clips the diagnostic or the check fails, `best_effort` can deliver the original output. With masking as the only policy, the descriptor selects `native_fallback`. `aw config descriptor` rejects `tool_output_mask: enforce` because this profile cannot withhold a failed result.

For an SDK application with the separately installed [Ask Provider](../../../../providers/ask/README.md)
and an approval callback, set `providers.ask.shell_approval: enforce` in the
short policy to request confirmation on each mapped shell call. Remove the
`ask` entry to disable it. [Apply the change between sessions](../../../developer-guide/en/aw/deployment/policy-updates.md).

## Edit configuration

Exit Agents using this configuration, then stop the service and make a backup.

```bash
aw service stop --config "$AW_HOME/aw.yaml"
cp "$AW_HOME/aw.yaml" "$AW_HOME/aw.yaml.bak"
aw config show --config "$AW_HOME/aw.yaml"
```

Edit the YAML directly. Use actual absolute paths; AW does not expand variables such as `$HOME`. Keep the file and parent directory owned by the current user and protected from other writers. `show` includes private configuration values; check before sharing.

Validate and restart after editing.

```bash
aw config validate --config "$AW_HOME/aw.yaml"
cd "$AW_HOME/workspace"
aw run --config "$AW_HOME/aw.yaml" --agent qoder
```

Validation should print `configuration valid`, and launch should open Qoder. Confirm the rule with an actual tool call. To roll back, exit the Agent, stop the service, restore the `.bak` file and restart.

## Select tools for a Hook step

Add `match` to an existing step in `tool.before.steps` or `tool.after.steps`. For example, a configuration declaring both Qoder and OpenClaw can select their Shell tools.

```yaml
match:
  tools: ["native:qoder:Bash", "native:openclaw:exec"]
```

Both event and step selectors must match. Omitting `match` selects all tools. Native names are case-sensitive; scanning another tool also requires its Provider [input mapping](../../../developer-guide/en/aw/providers/sec-core.md#configure-a-provider). See the [configuration reference](../../../developer-guide/en/aw/configuration.md) for selector syntax.

## Select targets for a Hook

When one file declares both `qoder` and `qwenpaw` in `spec.agents`, add this event under `spec.events` to enable session-start observation only for `qoder`:

```yaml
session.start:
  enabled: true
  match: { agents: [qoder] }
  steps: []
```

For a shared QwenPaw, Qoder SDK, Pi, DeepSeek Harness, Codex and Hermes policy, omit the target selector. The following step under `spec.events` calls the `record` operation of a Provider named `audit` at each adapter’s [session boundary](capabilities.md). The same file can also define `tool.after`.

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

`--agent` selects a target name in `spec.agents`. Qoder starts in the current working directory; arguments after `--` pass to the native program.

```bash
aw run --config "$AW_HOME/aw.yaml" --agent qoder -- -p 'Read the current directory with a tool.'
```

### OpenClaw

Use OpenClaw with an initialized profile; 2026.9.6 is the verified baseline. Other releases must provide the same native plugin interfaces. Stop the Gateway using that profile, then replace these placeholders with absolute paths to the existing installation and configuration.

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

Wait for `AW openclaw native hooks ready`, then use a client connected to that Gateway. `agent --local` bypasses it. Select the corresponding template above to enable security or compression.

### QwenPaw

Use the existing initialized `QWENPAW_WORKING_DIR` with an App/API target from
the [QwenPaw integration guide](../../../developer-guide/en/aw/agents/qwenpaw.md).
Each AW launch installs a separate temporary plugin and preserves existing
plugin names and settings. QwenPaw keeps ownership of `config.json`, plugin
configuration and dynamic MCP updates. Select covered tools explicitly; native
permissions continue to apply to tools outside those selectors.

### DeepSeek Harness

Use the [headless DSH integration guide](../../../developer-guide/en/aw/agents/deepseek-harness.md)
for the verified version, `aw run` command and sec-core tool policy.

## Custom rules and service deployment

Custom rules can read tool events and return a JSON boolean; see the [Hook tutorial](../../../developer-guide/en/aw/providers/hooks.md).
Application deployers configure resident [policy updates](../../../developer-guide/en/aw/deployment/policy-updates.md), [external process attachment](../../../developer-guide/en/aw/deployment/process-attach.md), and [shutdown and concurrency](../../../developer-guide/en/aw/deployment/lifecycle.md).

## Record native configuration sources

For applications integrating the shared native-loader API, AW can record source
references alongside its policy. Keep native configuration in its original
files. The built-in `aw run` Adapters still select sources through their existing
options; a source declaration alone does not change loading or activate coverage.

With the existing private `AW_HOME` and `qoder` target from installation, record
an already selected native project source:

```bash
cat > "$AW_HOME/native-source.json" <<'JSON'
{"id":"project","kind":"file","scope":"project","reference":"./native.yaml"}
JSON
chmod 600 "$AW_HOME/native-source.json"
aw config add-native-source --config "$AW_HOME/aw.yaml" --agent qoder \
  --definition "$AW_HOME/native-source.json"
aw config native-sources --config "$AW_HOME/aw.yaml" --agent qoder
```

Expect `declared_not_loaded` / `not_admitted` and the source's index and category.
No native contents or credentials are printed. The Adapter owns relative-path
resolution and actual source precedence. To remove the reference, run:

```bash
aw config remove-native-source --config "$AW_HOME/aw.yaml" --agent qoder --id project
```

The original native file is retained. See the [editor and loader reference](../../../developer-guide/en/aw/reference/configuration-editor.md#native-source-references)
for source fields, atomic editing, load/admission states and current integration scope.
