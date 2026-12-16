# AW quickstart

[中文版](../../zh/aw/index.md)

AW adds tool safety checks, output compression, and custom Hook policies to your existing Agent on Linux.
Follow this guide to install AW, start Qoder CLI, verify one tool call, and stop the local AW service.
Your Agent keeps its own UI, model credentials, and native permissions.

## Prerequisites

- **OS**: Linux host. Prebuilt CI archives require Linux `x86_64` and `glibc >= 2.39` (such as Ubuntu 24.04).
- **Agent**: Qoder CLI installed and signed in (`qodercli` on `PATH`; verified baseline: `1.1.64`). See [Configuration and launch](configuration.md) for other Agents.
- **Account**: Run all commands below as your normal user account.

## 1. Install AW

1. Obtain an `aw-core` archive from GitHub Releases, CI artifacts, or a [source build](../../../../contribute/en/aw/building.md), and verify its checksum as shown in the [installation guide](installation.md#get-a-package).

   `anolisa install aw` and published AW RPM repositories are not yet available. If AW is already installed, set `AW_PREFIX` to its prefix and skip to step 2.

2. Extract the archive and install `aw` into `$HOME/.local`.

   ```bash
   export AW_PREFIX="$HOME/.local"
   make install PREFIX="$AW_PREFIX"
   export PATH="$AW_PREFIX/bin:$PATH"
   aw --version
   ```

3. Confirm that `aw --version` prints the installed version number and exits with `0`.

## 2. Create configuration

Keep configuration and runtime state in a private mode `700` directory outside installed payloads.
The starter policy below runs Qoder with an empty policy; no Provider or backend is required.

1. Set environment variables and create private directories.

   ```bash
   export AW_HOME="$HOME/aw"
   export AW_QODER="$(command -v qodercli)"
   install -d -m 700 "$AW_HOME" "$AW_HOME/workspace"
   qodercli --version
   ```

   Confirm that `AW_QODER` resolves to an absolute executable path.

2. Initialize and validate `aw.yaml`.

   ```bash
   aw config init --prefix "$AW_PREFIX" \
     --config "$AW_HOME/aw.yaml" --state-dir "$AW_HOME/state" \
     --qoder "$AW_QODER"
   aw config validate --config "$AW_HOME/aw.yaml"
   ```

   `aw config init` refuses to overwrite an existing `aw.yaml`. Confirm that `aw config validate` prints `configuration valid`.

<a id="run-a-session"></a>

## 3. Launch and verify a tool call

1. Start Qoder through AW from the workspace directory (`qoder` is the target name generated in `aw.yaml`).

   ```bash
   cd "$AW_HOME/workspace"
   aw run --config "$AW_HOME/aw.yaml" --agent qoder
   ```

2. Confirm that AW prints `AW instance ...; service ...` and opens the Qoder interface.

3. Ask Qoder to read the current directory with a tool, approve its native permission prompt, and confirm that the tool result appears.

This first run verifies the launch path. An empty policy performs no security checks or output compression; continue to [Add capabilities](#add-capabilities) to enable Providers.

## 4. Stop when finished

Before stopping the local AW service, exit all Agents that share `$AW_HOME/aw.yaml`.

1. Exit Qoder.
2. Inspect and stop the AW service.

   ```bash
   aw service status --config "$AW_HOME/aw.yaml"
   aw service stop --config "$AW_HOME/aw.yaml"
   ```

3. Confirm that `aw service stop` exits with `0`. Stopping preserves your configuration and audit records.

See [Operations](operations.md) for startup troubleshooting, upgrades, and full cleanup.

<a id="choose-capabilities"></a>

## Add capabilities

Install the Provider and its backend, enable the policy (using an `aw/v1alpha2` short capability policy for Shell scanning and tool-output compression, or an explicit `aw/v1alpha1` template), and verify the effect with a real tool call:

| Goal | Guide |
| --- | --- |
| Compress tool outputs | [Use Tokenless](tokenless.md) |
| Check commands, prompts, PII, and Skills | [Use sec-core](security.md) |
| Correlate AgentSight records with a run | [Connect AgentSight](observability.md) |

Native Agent permissions keep precedence. AW Hook checks do not replace OS sandboxing.

<a id="start-here"></a>

## Next steps and reference

| Task | Guide |
| --- | --- |
| Choose another Agent, enable short policies, or edit rules | [Configuration and launch](configuration.md) |
| Look up subcommands, options, defaults, and examples | [CLI reference](cli-reference.md) |
| Check status, stop, upgrade, or troubleshoot | [Operations](operations.md) |
| Compare Hook, MCP, and policy-update support | [Capability support matrix](capabilities.md) |
| Integrate Python or Node.js SDK applications | [Runtime SDKs](../../../developer-guide/en/aw/deployment/native-sdk.md) · [Python SDK](../../../developer-guide/en/aw/deployment/python-sdk.md) |
| Build and connect an external Provider | [Provider development](../../../developer-guide/en/aw/providers/index.md) · [Protocol](../../../developer-guide/en/aw/providers/protocol.md) |
| Browse all integration and deployment guides | [Developer guide](../../../developer-guide/en/aw/index.md) |
