# Use Tokenless

[中文版](../../zh/aw/tokenless.md)

The `Tokenless` Provider compresses tool text outputs to save model context and can suggest more concise commands on Linux.
Security checks and native Agent permissions keep precedence.

## Install and enable

Prerequisites:
- Install the Tokenless backend CLI using the [Tokenless guide](../tokenless/index.md). It embeds the required patched RTK `0.49.0`, so no separate RTK install is needed.
- Complete [AW installation](installation.md) and export `AW_HOME`, `AW_QODER`, `AW_NODE`, and `AW_OPENCLAW` (see [OpenClaw setup](configuration.md#openclaw)).
- Do not enable a duplicate native Tokenless plugin in the same session.

1. Unpack and install the `Tokenless` Provider bridge into your user extension prefix. (For a root-managed extension prefix, use `sudo` and explicit `--scope system`.)

   ```bash
   export AW_VERSION=0.3.0
   export AW_TOKENLESS_BUNDLE="aw-provider-tokenless-$AW_VERSION-linux-$(uname -m)"
   tar -xzf "$AW_TOKENLESS_BUNDLE.tar.gz"
   export AW_EXTENSION_PREFIX="$HOME/.local/lib/aw/extensions"
   install -d -m 700 "$HOME/.local/lib/aw"
   aw install --prefix "$AW_EXTENSION_PREFIX" --bundle "$PWD/$AW_TOKENLESS_BUNDLE"
   export AW_TEMPLATE_DIR="$PWD/$AW_TOKENLESS_BUNDLE/templates"
   ```

2. Verify the Tokenless RTK version, generate `$AW_HOME/tokenless.yaml`, validate it, and launch Qoder.

   ```bash
   export AW_TOKENLESS_CLI="$(command -v tokenless)"
   export AW_PROVIDERS_DIR="$AW_EXTENSION_PREFIX/libexec/aw/providers"
   "$AW_TOKENLESS_CLI" rtk --version
   aw config init --prefix "$AW_EXTENSION_PREFIX" \
     --config "$AW_HOME/tokenless.yaml" --state-dir "$AW_HOME/tokenless-state" \
     --template "$AW_TEMPLATE_DIR/tokenless.json" \
     --template-var "PROVIDERS_DIR=$AW_PROVIDERS_DIR" \
     --template-var "TOKENLESS_CLI=$AW_TOKENLESS_CLI" \
     --qoder "$AW_QODER" --node "$AW_NODE" --openclaw "$AW_OPENCLAW"
   aw config validate --config "$AW_HOME/tokenless.yaml"
   cd "$AW_HOME/workspace"
   aw run --config "$AW_HOME/tokenless.yaml" --agent qoder
   ```

3. Confirm that `"$AW_TOKENLESS_CLI" rtk --version` prints `rtk 0.49.0` and `aw config validate` prints `configuration valid`.

### Template and packaging choices

| Need | Action |
| --- | --- |
| `aw/v1alpha2` short capability policy | Add `--short` with `sec-core-tokenless.json` to enable Shell scanning and tool-output compression (see [Use the Provider capability policy](configuration.md#use-the-provider-capability-policy)). |
| Combine with sec-core scanning | Install and start [sec-core](security.md), select `sec-core-tokenless.json`, and pass `SEC_CORE_CLI` and `SOCKET`. |
| OpenClaw only | Select `tokenless-openclaw.json` or `sec-core-tokenless-openclaw.json` with [OpenClaw arguments](configuration.md#openclaw). These templates use block-and-retry so earlier approval plugins do not conflict with rewritten parameters. |
| Shared Qoder + OpenClaw | `tokenless.json` rewrites Qoder in place and uses block-and-retry for OpenClaw; `sec-core-tokenless.json` adds Shell scanning for both. |
| RPM / Makefile / other runtimes | Set `PROVIDERS_DIR` to the installed root, configure absolute `transport.argv` directly, or see [Tokenless Provider reference](../../../developer-guide/en/aw/providers/tokenless.md). |

## Compress DeepSeek Harness results

1. Copy [aw.deepseek-tokenless-post.yaml](../../../../src/aw/crates/aw-service/examples/aw.deepseek-tokenless-post.yaml) into your AW config directory and update paths for DSH, the installed Provider, Tokenless CLI, and both state directories.
2. Launch with `aw run --config "$AW_CONFIG" --agent dsh -- "Review this repository"`, or attach to a DSH ACP process loading the AW plugin at startup (see [Connect to a native ACP process](../../../developer-guide/en/aw/agents/deepseek-harness.md#connect-to-a-native-acp-process)).

This configuration runs the original command once and compresses eligible text before the next model request.

## Runtime behavior

- **Pre-tool rewrite**: With `replace_input` enabled on the first before step and `on_error: block` on all before steps (AW `0.1.1+`; AW `0.1.0` uses retry suggestions), Tokenless rewrites supported commands in place before security checks and native permissions run. See [PreTool and permission behavior](../../../developer-guide/en/aw/providers/tokenless.md#pretool-and-permission-behavior).
- **Post-tool compression**: Supported successful text results are compressed. Failed results, images, and unsupported outputs stay unchanged.
- **Fail-safe fallback**: Compression errors, timeouts, or zero savings preserve the original output. Compression never overrides a security denial.
- **Boundaries**: AW invokes only the configured absolute Tokenless CLI path (never a separate user RTK). Compressed outputs have no recovery command in AW.

## Check results

1. Ask the Agent to run a text-producing tool (such as reading a file or checking `git status`).
2. In a second terminal with the same `AW_PREFIX`, `PATH`, and `AW_HOME`, query the summary:

   ```bash
   aw inspect --config "$AW_HOME/tokenless.yaml" --json
   ```

3. Inspect the Tokenless card and recent step records:
   - `no_data`: No statistics have been recorded yet.
   - `unsupported`: Configuration lacks query settings (newly generated configs include them; for older files, see [Read-only panel queries](../../../developer-guide/en/aw/providers/tokenless.md#read-only-panel-queries)).
   - Error: Check the Provider path and Tokenless data directory.

Statistics attribute records by the AW target name passed to `aw run --agent` (for example, `qoder-work` and `qoder-test` stay separate, while reusing one name across configs aggregates them).
Verify actual context adoption from the Agent's outputs and actual cost savings from your model provider's billing usage.

## Data and privacy

AW audit stores metadata only; Tokenless maintains a separate data directory whose default stats may store full before/after tool text, and local SLS logs record metrics and target names (which may be shipped by an existing collector).
Avoid putting sensitive information in AW Agent target names, and inspect stats/logs before sharing them.

To disable Tokenless recording while keeping compression active:

1. Exit running Agents and stop the existing AW service (`aw service stop --config "$AW_HOME/tokenless.yaml"`).
2. Export both disable flags before relaunching AW:

   ```bash
   export TOKENLESS_STATS_ENABLED=0
   export TOKENLESS_SLS_ENABLED=0
   ```

Disabling recording preserves historical data. See [Tokenless configuration and privacy](../tokenless/configuration-and-privacy.md) for more controls.

## Disable

1. Exit the Agent and stop the AW service:

   ```bash
   aw service stop --config "$AW_HOME/tokenless.yaml"
   ```

2. Remove the Tokenless steps and unused Provider entry from your YAML, run `aw config validate`, and relaunch.

Disabling Tokenless leaves existing statistics in the Tokenless data directory.
