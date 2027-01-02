# Tokenless User Manual

[中文版](../../zh/tokenless/index.md)

Tokenless is designed for tool-heavy AI agents. Its CLI compacts schemas and tool responses, while its adapters can also rewrite shell commands, check tool dependencies, and pass compressed results to an agent. The exact effect depends on the host framework: some adapters replace the original result, while others add compressed context without removing the original.

Start with the [Quick Start](index.md) if this is your first use.

## Quick start

Install Tokenless, connect it to Claude Code, run one real task, and verify a
before/after Token record in about three minutes. Tokenless works in the
background, so your prompts and normal Agent workflow do not change.

Savings vary by workload. Tool-heavy tasks usually show the clearest result;
short or conversation-only tasks may show little change.

### 1. Install Tokenless and connect Claude Code {#install-tokenless}

Choose an installation method based on your use case:

| Method | Use case | Description |
|--------|----------|-------------|
| [anolisa CLI](#method-a-anolisa-cli-recommended) | Full ANOLISA component management | Unified management of all components and adapters |
| [RPM](#rpm-alinux) | Alinux with the YUM repository configured | Managed package through `yum`, then adopted into anolisa system state |
| [npm](#method-b-npm) | Standalone CLI and adapter install | Prebuilt binaries + adapter resources for developers |
| [curl](#method-c-curl-standalone-install) | One-liner on Linux or macOS | Uses npm when available (needs Node.js 16.7+), otherwise builds from source (needs a Rust toolchain) |
| [Skill](#method-d-skill-for-agents) | Agent-driven install | Skill-based installation for agent frameworks |

#### Method A: anolisa CLI (recommended)

This quick path uses Claude Code as the example Agent:

```bash
curl -fsSL https://get.agentic-os.sh | bash
export PATH="$HOME/.local/bin:$PATH"
anolisa install tokenless
anolisa adapter enable tokenless claude-code
```

If the anolisa CLI is already installed, start with `anolisa install
tokenless`. The PATH line is needed only when a fresh installation reports
that `~/.local/bin` is not available in the current Shell.

Using another Agent? Follow the matching setup path in
[Use another Agent](#use-another-agent); the remaining steps stay the same.
The Agents listed below use `anolisa adapter enable`, including OpenCode.
OpenCode also provides a bundled lifecycle script for npm or manual installations.

#### RPM (Alinux) {#rpm-alinux}

Alinux users with the YUM repository configured may install the managed RPM
instead of running the CLI installer:

```bash
sudo yum install anolisa tokenless
sudo anolisa --install-mode system adopt tokenless
```

The RPM build produces these separately selectable packages:

| Package | Contents and use |
|---|---|
| `tokenless-core` | CLI and RTK; sufficient for direct CLI use |
| `tokenless-plugins` | All framework plugins, hooks, common resources and lifecycle scripts; requires the exact matching core |
| `tokenless` | Compatibility package requiring both roles at the exact same version and release; no runtime payload of its own |

Existing `tokenless` installations upgrade through the compatibility package
and retain their integration resources. To use the role packages without
ANOLISA management, install `tokenless-core` alone or `tokenless-plugins`
(which also installs core), then register the desired framework through its
bundled installer as the framework user. Installing plugins does not activate
them automatically. Raw, npm and source installation keep their existing
delivery formats.

`adopt` records the directly installed RPM in system state, so the adapter
commands can use its component contract. Upgrades and removal go through `yum`;
see [Troubleshooting · YUM/RPM installation](troubleshooting.md#yumrpm-installation).

The methods below install the CLI on their own and create no anolisa component
record, so `anolisa adapter enable` does not apply to them.

#### Method B: npm

Requires Node.js 16.7+ — that is the release `fs.cpSync` arrived in, and the package postinstall uses it to place the adapter resources. Automatically installs the prebuilt `tokenless` binary and the framework adapter resources for your platform:

```bash
npm install -g anolisa-tokenless
tokenless --version
```

After installation, the adapter resources are located at `~/.local/share/anolisa/adapters/tokenless/`. An npm install creates no anolisa component record, so `anolisa adapter enable` does not apply to it — enable adapters as described in [Enable the adapter for your install method](#enable-the-adapter-for-your-install-method).

That directory is shared with the anolisa CLI. When it already belongs to a managed component install, the package postinstall keeps it unchanged and says so instead of replacing resources a component record still refers to; pass `ANOLISA_TOKENLESS_FORCE_ADAPTERS=1` to take it over anyway. This protection ships in the first npm release built from the change described on this page: published packages up to and including `0.8.2` predate it and replace that directory unconditionally, so back up a managed adapter tree before installing one of them (check with `npm view anolisa-tokenless version`).

The postinstall also enables the `claude-code` adapter: it runs that adapter's own `install.sh`, which registers the plugin with the Claude CLI when one is reachable (`CLAUDE_BIN` selects which). With no Claude CLI it skips registration and says so rather than failing the install. That registration lives in Claude's own configuration — outside the npm prefix and outside the adapter directory — so removing the package does not by itself remove it.

**Uninstalling a direct npm install (Method B)** has its own entry point, and it is *not* `scripts/uninstall.sh`. Deregister first, then remove the package:

```bash
# 1. every adapter you enabled, e.g. claude-code
bash ~/.local/share/anolisa/adapters/tokenless/claude-code/scripts/uninstall.sh
# 2. then the package itself
npm uninstall -g anolisa-tokenless
```

`scripts/uninstall.sh` is the **curl installer's** uninstaller (Method C). It is driven by the receipt at `~/.local/share/tokenless/install-receipt`, which only that installer writes, so on a direct npm install it stops immediately with `No install receipt found` and changes nothing. Use it only for a curl install.

Release package targets:

| Platform | Architecture | npm package |
|----------|-------------|-------------|
| Linux (glibc) | x86_64 | `@anolisa/tokenless-linux-x64` |
| Linux (glibc) | aarch64 | `@anolisa/tokenless-linux-arm64` |
| macOS | x86_64 (Intel) | `@anolisa/tokenless-darwin-x64` |
| macOS | aarch64 (Apple Silicon) | `@anolisa/tokenless-darwin-arm64` |
| Windows | x86_64 | `@anolisa/tokenless-win32-x64` |

Since 0.9.0, every Tokenless version on npm includes the root package and all five platform packages. npm publication is a separate step after the GitHub release, so a new version can reach npm later. npm installation requires the root package and the matching platform package at the same version. Check availability with `npm view anolisa-tokenless version` and `npm view @anolisa/tokenless-darwin-x64 version` or `npm view @anolisa/tokenless-win32-x64 version`. See [Platform support](#platform-support) for the available installation routes.

#### Method C: curl standalone install

A one-liner install script that prefers npm and builds from source instead. The choice between the two is made **before** npm runs — when npm is missing, the platform is musl Linux, or you set `TOKENLESS_FORCE_BUILD=1`. Once `npm install` has been invoked the installer does **not** switch method automatically: npm's exit status cannot prove that its postinstall left no framework registration behind, so a failure at that stage is reported as an incomplete installation — keeping and naming whatever could not be rolled back — rather than as a successful source build. Re-run it, or build from source explicitly with `TOKENLESS_FORCE_BUILD=1`:

```bash
curl -fsSL https://raw.githubusercontent.com/agentic-os-org/ANOLISA/main/src/tokenless/scripts/install.sh | bash
```

Prerequisites depend on which path the script takes:

| Path | Taken when | Requires | Installs |
|------|-----------|----------|----------|
| npm | npm is present and the platform is glibc Linux or macOS | `curl`, `tar`, Node.js 16.7+ with `npm` | `tokenless` and the adapter resources |
| Source build (Linux only) | chosen **before** npm runs: npm is missing, the platform is musl Linux, or `TOKENLESS_FORCE_BUILD=1`. Not selected automatically once `npm install` has been invoked — see the failure note above | `curl`, `tar`, a Rust toolchain (`cargo`) 1.91 or later, `git`, `patch` | the `tokenless` CLI only — no adapters |

The script supports Linux and macOS only; on Windows it exits with an error, so use WSL2 there. Its source-build path is Linux-only as well: on macOS the installer either takes the npm path or exits with an error, and never invokes `cargo`.

Pin a version or set a custom install directory. Pass the variables to `bash`, not to `curl`:

```bash
curl -fsSL https://raw.githubusercontent.com/agentic-os-org/ANOLISA/main/src/tokenless/scripts/install.sh | TOKENLESS_VERSION=0.7.4 bash
curl -fsSL https://raw.githubusercontent.com/agentic-os-org/ANOLISA/main/src/tokenless/scripts/install.sh | TOKENLESS_INSTALL_DIR=/usr/local/bin bash
```

A pinned version is a hard pin: the source build downloads only the matching `tokenless/v<VERSION>` tag. If that tag does not exist the installer fails instead of silently building `main`.

The installer records what it created in `~/.local/share/tokenless/install-receipt`. To remove exactly those paths later:

```bash
curl -fsSL https://raw.githubusercontent.com/agentic-os-org/ANOLISA/main/src/tokenless/scripts/uninstall.sh | bash
```

#### Method D: Skill (for agents)

When an agent framework (cosh-ng, OpenClaw, Hermes, etc.) needs to install and manage Tokenless on its own, use the Skill method.

The Skill file is at `src/os-skills/ai/install-tokenless/SKILL.md` in the repository. An agent that loads this file can complete installation and configuration automatically.

The published `os-skills` 0.8.1 bundle includes this Skill. On Linux, with the anolisa CLI available, install the managed bundle using `anolisa install os-skills --backend raw`. If you installed `os-skills` directly via RPM and have yet to adopt it, first record that installation in ANOLISA with `sudo anolisa --install-mode system adopt os-skills`.

With an ANOLISA-managed `os-skills` 0.8.1 or later installed, run `anolisa adapter enable os-skills openclaw` or `anolisa adapter enable os-skills hermes` as the target framework user to deploy the Skill into that framework's skill directory.

Alternatively, point your agent framework at the repository Skill file path, or pass its contents directly to the agent. The Skill contains complete installation, verification, and framework integration guidance.

After installing Tokenless, enable the adapter for the target agent framework. The Skill guides this step automatically and follows whichever method it used, so apply the matching row of [Enable the adapter for your install method](#enable-the-adapter-for-your-install-method).

#### Enable the adapter for your install method {#enable-the-adapter-for-your-install-method}

Installation only places files on disk; it does not register Tokenless with an agent. How you enable it depends on how you installed it:

| Install method | Adapter resources | How to enable |
|----------------|-------------------|---------------|
| anolisa CLI (Method A) | installed with the component | `anolisa adapter scan`, then `anolisa adapter enable tokenless <framework>` |
| npm (Method B), or curl (Method C) through its npm path | copied by the package postinstall to `~/.local/share/anolisa/adapters/tokenless/` | run the framework's bundled script, for example `bash ~/.local/share/anolisa/adapters/tokenless/claude-code/scripts/install.sh`. `anolisa adapter enable` is unavailable here because an npm install creates no anolisa component record |
| curl (Method C) through its source-build path | none | not applicable — this is a CLI-only install. Use the `tokenless` subcommands directly, or reinstall through Method A or B for agent integration |
| Skill (Method D) | whichever method the Skill ran | follow that method's row |

Restart the agent CLI, IDE, or gateway after enabling.

### 2. Run one real task

Restart Claude Code so it loads the adapter, then start a new session and run a
tool-heavy task. For example:

> Run the full test suite for this repository and summarize only the failures.

You do not need to mention Tokenless in the prompt.

### 3. Verify the saving

After Claude Code uses a Shell, API, or another supported tool, run:

```bash
tokenless stats list --limit 5
tokenless stats summary
```

Example output (values vary by workload):

```text
Showing 1 record(s):
================================================================================
[ID:42] 2026-08-12 10:20:30 | claude-code | Session:- | Tool:- | Chars:5120→2880(-2240) | Tokens:1280→720(-44%)

Tokenless Statistics Summary
============================================================
Total Records: 1

Character Savings:
  Before: 5120 chars
  After:  2880 chars
  Saved:  2240 chars (43.8%)

Token Savings:
  Before: 1280 tokens
  After:  720 tokens
  Saved:  560 tokens (43.8%)

Breakdown by Operation:
----------------------------------------
  compress-response: 1 records
    Chars: 5120 -> 2880 (-43.8%)
    Tokens: 1280 -> 720 (-43.8%)
```

You are done when `stats list` contains a record whose estimated Token count
decreases from before to after. To inspect exactly what changed, copy its ID:

```bash
tokenless stats diff <record-id>
```

For a visual view of savings over time, follow the
[AgentSight guide](../agentsight/integrations.md#tokenless-token-savings).
When Tokenless and AgentSight run as the same user, the Dashboard reads local
Tokenless statistics without requiring SLS.

If no record appears, the content may not have passed through Tokenless or may
not have become shorter. Check the adapter and component health:

```bash
anolisa adapter status tokenless
anolisa doctor tokenless
```

Then see
[No statistics appear after setup](troubleshooting.md#no-statistics-appear-after-enabling-the-adapter).

Token counts are estimates for content processed by Tokenless, not a direct
measurement of the model bill. Statistics and diffs may contain original tool
content; avoid sharing their output when it contains sensitive data. See
[Measuring savings](measuring-savings.md) and
[Configuration and data privacy](configuration-and-privacy.md) for details.

### Use another Agent

Scan the machine, then enable only the Agent you use:

```bash
anolisa adapter scan
```

| Agent | Setup |
|-------|-------|
| cosh-ng | `anolisa adapter enable tokenless cosh` |
| OpenClaw | `anolisa adapter enable tokenless openclaw` |
| Hermes | `anolisa adapter enable tokenless hermes` |
| Qoder | `anolisa adapter enable tokenless qoder` |
| Claude Code | `anolisa adapter enable tokenless claude-code` |
| Codex | `anolisa adapter enable tokenless codex` |
| DeepSeek Harness (dsh) | `anolisa adapter enable tokenless dsh --profile <profile>` |
| OpenCode | `anolisa adapter enable tokenless opencode` |
| Qwen Code | `anolisa adapter enable tokenless qwencode` |
| QwenPaw | `anolisa adapter enable tokenless qwenpaw` |

Restart the Agent CLI or IDE after setting it up. OpenClaw also requires
`openclaw gateway restart`; if its security check rejects the plugin, follow
the [OpenClaw integration instructions](framework-integration.md#2-enable-one-adapter).
For DeepSeek Harness, `<profile>` is required and must match the name used by
`dsh --profile <profile>`; restart that profile after enabling the bundle.
To enable more than one profile, repeat `--profile` in the same command:

```bash
anolisa adapter enable tokenless dsh \
  --profile web \
  --profile headless
```

Every later enable or re-enable replaces the entire recorded profile set.
Include every profile that should retain Tokenless each time.

OpenCode is available through the same adapter command. The bundled lifecycle script remains an
alternative for npm installations that have no ANOLISA component record.

### Optional: test compression without an Agent

Use this deterministic check when you want to confirm the standalone CLI
before enabling an adapter:

```bash
tokenless compress-response <<'JSON'
{
  "status": "ok",
  "data": {
    "name": "demo",
    "items": [1, 2, 3]
  },
  "debug": {
    "trace": "verbose"
  },
  "metadata": null
}
JSON

tokenless stats list --limit 1
```

This example compacts formatting whitespace while retaining all fields and
values, including `debug`, `trace`, and `metadata: null`. Already compact input
that does not shrink is returned unchanged and is not recorded.

### Platform support

| Platform | anolisa CLI | npm | curl | Skill |
|----------|-------------|-----|------|-------|
| Linux x86_64/aarch64 (glibc) | Supported | Supported | Supported (npm path) | Supported (follows curl) |
| Linux with musl, such as Alpine | Not currently supported | Not currently supported | Source build only, needs a Rust toolchain | Source build only, needs a Rust toolchain |
| macOS Apple Silicon | Supported | Supported | Supported (npm path) | Supported (follows curl) |
| macOS x86_64 | Not currently supported | Supported | Supported (npm path) | Supported (npm path) |
| Windows | Not currently supported | x64: supported | Not supported, use WSL2 | Not supported, use WSL2 |

Notes on the boundaries above:

- macOS x86_64 uses the published `@anolisa/tokenless-darwin-x64` package through npm or the curl installer's npm path. The curl source-build fallback is refused on macOS — `scripts/install.sh` exits with an error instead of running `cargo`.
- curl on macOS relies on its npm path. Its source-build fallback is validated on Linux only, and the installer refuses to run it on macOS, so a macOS machine without npm has no supported curl path.
- The npm manifest declares `os: win32, linux, darwin` and includes the published Windows x64 package; Windows ARM64 is unsupported. The curl installer rejects Windows in `scripts/install.sh`; run that installer inside WSL2, where the Linux rows apply. The bundled installation Skill also documents a Linux/macOS Bash workflow.
- The Skill method delegates to the anolisa CLI, npm, or curl, so its support follows the method it selects.

To build the standalone CLI from source, see [User manual · Build the standalone CLI from source](index.md#build-the-standalone-cli-from-source).

### Next steps

- [Python SDK](../../../developer-guide/en/sdk/tokenless/index.md): framework-neutral and AgentScope layers with runnable examples
- [AgentScope SDK integration](../../../developer-guide/en/sdk/tokenless/agentscope.md): AgentScope 1.x, 2.x, and App attachment
- [Agent integration](framework-integration.md): product adapter activation
- [Capabilities and boundaries](#capabilities-and-boundaries): runtime behavior and limits
- [CLI reference](cli-reference.md): all subcommands and options
- [Measuring savings](measuring-savings.md): statistics, dual runs, and AgentSight/SLS
- [Configuration and data privacy](configuration-and-privacy.md): toggles, storage, and sensitive data
- [Troubleshooting](troubleshooting.md): common errors, upgrades, and uninstall

## Build the standalone CLI from source

Source builds are intended for development and debugging. The project currently validates and supports source builds on Linux only:

```bash
git clone https://github.com/agentic-os-org/ANOLISA.git anolisa
cd anolisa/src/tokenless
bash packaging/build/setup-rtk.sh
cargo build --release --locked -p tokenless-cli
./target/release/tokenless --version
```

`packaging/build/setup-rtk.sh` fetches the pinned RTK source with Git and applies the Tokenless patches; the build links RTK into `tokenless` and needs Rust 1.91 or later. This path produces only the standalone `tokenless` CLI. It does not install the agent integration resources. To use the complete feature set in an agent, install through the anolisa CLI, npm, curl, or Skill method as described in the [Quick Start](index.md).

## Build and install component files from source

From `src/tokenless` on Linux, build and install the CLI and framework
resources for the current user:

```bash
make build
make install
```

Register the desired framework separately with its bundled installer, as the
framework user.

## Build the Python SDK from source

CPython applications can use Tokenless in process instead of starting the CLI for every lifecycle
operation:

```bash
make python-wheel
python3 -m venv /tmp/tokenless-python
/tmp/tokenless-python/bin/pip install target/wheels/anolisa_tokenless-*.whl
```

The build requires a discoverable CPython 3.11+ development environment. The wheel uses the
CPython 3.11 stable ABI and remains specific to the operating system and architecture for which it
was built.

The Python SDK has two layers. The `anolisa-tokenless` package exposes the framework-neutral
`TokenlessSdk`, direct `TokenlessRuntime` operations, and typed `TokenlessStats` queries. The
same-version `anolisa-tokenless-agentscope` package maps that generic lifecycle to AgentScope. See
the [Python SDK guide](../../../developer-guide/en/sdk/tokenless/index.md) for both layers, runnable examples, and configuration.

## Capabilities and boundaries

| Capability | Behavior implemented in the current code | Important boundary |
|------------|------------------------------------------|--------------------|
| Schema compression | Removes `title` and `examples`, removes fenced and inline code from descriptions, collapses whitespace, and truncates descriptions | Common BeforeModel passes lossy transformations through without marker-authorized recovery; OpenCode's per-tool path and the direct CLI still compress (Qwen Code skips the declared event) |
| Content-aware response compression | Successful PostTool JSON is routed to `JsonCompressor`; recognized successful or `exit_code`-opted failing build/test/package-install output is routed to `BuildLogCompressor` for SGR cleanup, pnpm, Maven, Gradle, CTest, CMake/Ninja, and C/C++ compile layout compaction without recovery, and retrievable progress reduction (error status uses `DiagnosticFailure` mode); CSV/TSV is routed to `TabularCompressor`; supported search listings use `SearchResultsCompressor`; standard English `git status` command output is compacted losslessly without recovery by `VcsStatusCompressor`; standard `git log` / `git show --stat` command output is compacted in two stages by `VcsLogCompressor` (Stage 1 lossless without Stash for small/medium logs or hosts without recovery; Stage 2 single-key Stash body folding preserving full SHAs, subjects, key trailers, and all filenames for large logs); HTML pages, Git diffs, and browser accessibility snapshots are handled by their own domains (HTML and browser snapshots exclude error status) with the complete original retrievable through Stash; only a smaller end-to-end result is accepted | Other content domains pass through; Tool Errors also pass through unless the host supplies `exit_code` (opting into Level E1 hard/short-error passthrough or Level E2 compression verified by `FactInvariantGuard`, which fails safe on missing facts or >256 anchors in any category); recoverable reduction requires either Marker-authorized framework retrieval or a supported Marker command path |
| Search path sharing | Shares consecutive paths in numbered API search records and recognized native shell searches, including native Claude Grep, or a directory prefix in pure path lists from commands and APIs; retains every received record | Enabled by default; requires text replacement and a smaller byte-reversible view; file reads skip the path-list strategy |
| TOON encoding | Encodes JSON and keeps the JSON input when the estimated token count does not decrease | Replaces the original when the host accepts text replacement; hosts without replacement capability pass through |
| Command rewriting | Rewrites with RTK and submits shell input that runs through `tokenless rtk` when a rule is available | When the host's `post_tool_replacement` capability allows it, recognized build/test commands (`full_retrievable`, the default) and direct or built-in-wrapper `find`, `head`, `tail`, `grep`, and `rg` invocations (`full_retrievable` or `lossless_only`) keep the entire command native; `none` disables those exemptions so RTK rewriting applies (while disabling search path sharing alone does not restore rewriting); custom RTK wrapper prefixes are outside this protection |
| Tool Ready | Legacy pre-call checks for declared binaries, versions, configuration, permissions, and optional dependencies | Hard-disabled; it cannot inspect, repair, or block tool execution |
| Stash | Stores content removed by string, array, depth, or schema-description truncation, complete arrays behind record reduction, omitted Build Log progress intervals | One-hour TTL and 10,000 live entries by default; JSON field names and empty values alone do not trigger Stash writes |

The implementation contains no fixed saving-rate guarantee. Results depend on the payload, adapter delivery semantics, and the share of the model context that came from tool data. Measure your own workload as described in [Measuring savings](measuring-savings.md).

## How Tokenless participates in a tool call

After an adapter is enabled, a tool call may pass through these stages:

```text
Before the tool: hard-disabled Tool Ready hook → command rewrite
Before the tool: reserve recognized build/test commands; otherwise RTK rewrite → carry output-optimization state
After the tool: status and optimization bypass → JSON/CSV/TSV/Search/Build Log PostTool Pipeline → optional Stash/TOON → statistics
Before the model: schema compression → visible Marker extraction → conditional Retrieve declaration
Retrieve: visible-Marker authorization → byte-identical Stash read
```

This is a capability map, not a pipeline that every framework runs. For example, the content-aware
protocol path currently serves Cosh-NG, OpenClaw, Hermes, Qoder, supported Claude Code releases,
OpenCode, and DeepSeek Harness. Codex and Qwen Code do not replace post-tool output under their
current host contracts. See
[Agent integration](framework-integration.md).

## Behaviors to understand

### Installation does not enable every adapter

Whichever method you used — anolisa CLI, npm, curl, or Skill — installation only puts the component and its adapter resources on disk. It never registers Tokenless with an agent. The enable step differs per install method, because the three production paths leave different things behind:

| Install method | Adapter resources | Enable step |
|----------------|-------------------|-------------|
| anolisa CLI | installed with the component, plus an anolisa component record | `anolisa adapter enable tokenless <framework>` |
| npm, or curl through its npm path | copied by the package postinstall to `~/.local/share/anolisa/adapters/tokenless/`; no anolisa component record exists | run the framework's bundled script, for example `bash ~/.local/share/anolisa/adapters/tokenless/claude-code/scripts/install.sh`. `anolisa adapter enable` cannot be used here |
| curl through its source-build path | none — the build installs the `tokenless` CLI only | not applicable. This is a CLI-only install; use the `tokenless` subcommands directly, or reinstall through the anolisa CLI or npm for agent integration |
| Skill | whichever of the above the Skill ran | follow that method's row |

CLI-only use does not require an adapter.

Disabling follows the same split: `anolisa adapter disable tokenless <framework>` applies to anolisa CLI installs, while an npm-based install is disabled through the framework's own uninstall script or by removing the hook registration the install script created.

### “Compression off” affects only compression operations

With `compression_enabled=false` or `TOKENLESS_COMPRESSION_ENABLED=0`, `compress`,
`compress-schema`, `compress-response`, and `compress-toon` still calculate predicted savings and
may write statistics, but return the original input. They do not write Stash entries in this mode.

This setting does not disable RTK command rewriting, adapter execution, or retrieval. Tool Ready is independently hard-disabled. To stop all Tokenless behavior in an agent, disable the adapter:

```bash
anolisa adapter disable tokenless <framework>
```

### Compression trigger conditions and thresholds

Adapters do not compress every tool result. For response compression, compressed content is produced only when all of the following hold:

1. Compression is not switched off. With `compression_enabled=false` or `TOKENLESS_COMPRESSION_ENABLED=0` the run becomes a dry-run: statistics are still calculated, but the original text is returned (see the previous section).
2. File-content tools such as Read/Glob/LSP/NotebookRead and their aliases retain their content. Native Claude Code `Grep` results in no-context content mode can use lossless search path sharing. Non-file command and API results can also share pure path lists by content; this does not expand file-read eligibility (see [Controlling search path sharing](#controlling-search-path-sharing)).
3. The response reaches the minimum length. Core skips responses shorter than 200 characters on the shared response hook, OpenClaw, and Hermes paths. Length is counted in characters, not bytes.
4. The content matches a supported domain. Threshold-based response compression works on JSON objects and arrays; plain text is compressed only by a matching text compressor, and which compressors can fire depends on the path:
   - **4a. Shared response hook path:** output that arrives as plain text (not JSON) is routed to the content-aware text compressors (build/test log terminal cleanup, diagnostic error-log compression, and progress reduction, CSV/TSV table compaction, search path sharing for API records, recognized shell searches, and non-file command/API path lists, lossless English `git status` compaction, two-stage `git log` compaction, HTML page rendering, Git diff context cropping, and browser-snapshot re-encoding (the latter two enabled by default when recovery is available)) described in [Adapter processing rules](framework-integration.md#adapter-processing-rules); the table rules are detailed in [CSV/TSV compaction preserves complete tables](#csvtsv-compaction-preserves-complete-tables) and the search rules in [Controlling search path sharing](#controlling-search-path-sharing). For shell tools, the hook forwards `exit_code`, first unwraps the envelope's dominant text field (`stdout` or `stderr`, at least 200 characters, or 2,000 for Cosh-NG structured object envelopes; a Bash `stdout` that starts with `diff --git` is unwrapped even below that minimum) into the text slot and later re-injects the compressed text into a same-shaped envelope; replaceable plain-string error results with `exit_code` are also forwarded for diagnostic error compression. Qoder native Bash always selects its string `stdout`, including short or empty values; `stderr` and all other fields remain unchanged. QwenWork forwards `exit_code` and composes any local `stderr`/`stdout` sibling stream and `[exit code: N]` into single-text shell replacements only when net benefit holds. In real Qoder 1.1.78 Bash probes, process stderr was merged into `stdout`; failed commands retained their errors without calling PostToolUse. An empty hook response means no replacement, not an empty tool result.
   - **4b. OpenClaw:** a plain string, or a `toolResult` message whose content is exactly one valid text block, takes the replaceable text path. Any other `toolResult` — multiple text blocks, image blocks, or empty/invalid content — is skipped as-is: the plugin returns before calling Core, so such results are neither compressed nor recorded in statistics. Non-`toolResult` objects and arrays, including a shell envelope such as `{"stdout": ...}`, are passed to Core whole as structured JSON with text replacement disabled, so the envelope keeps its top-level shape and only JSON-domain compression applies.
   - **4c. Hermes:** for shell tools, Hermes unwraps the envelope's `output` field, sends that text to Core with replacement allowed, and restores the compressed text into the same envelope; other tools' results go through directly.

   The shared response hook additionally skips skill-like text with YAML frontmatter before spawning a compression subprocess (Core passes such text through anyway).
5. The compressed result is strictly smaller. When neither response compression nor TOON encoding makes the content smaller, the original text is kept.

After these checks, truncation strength depends on the tool category. Categories and thresholds are defined in `tool_categories.json` inside the adapter directory (the single source of truth shared by all adapters); built-in safe fallbacks are used when the file is missing or invalid:

| Category | Representative tools | String truncation threshold | Array truncation threshold | Maximum nesting depth |
|----------|----------------------|------------------------------|----------------|-----------------------|
| Content retrieval | Read, Glob, Grep, LSP, NotebookRead and aliases | Compression skipped | — | — |
| Shell/exec | Bash, Shell, exec, terminal, etc. | 65,536 characters | 128 items | 8 |
| Other structured tools | Any tool not in the two categories above | 1,048,576 characters | 65,536 items | 32 |

Threshold semantics: a string longer than the threshold is cut at the threshold (retrievable through Stash when Stash is enabled). An array is truncated only when it is longer than the category threshold plus the tail window: the leading items up to the threshold and the last 8 items (the default tail window) stay inline, the dropped middle segment is retrievable through Stash when enabled, and a marker separates the two windows. Arrays of at least 33 JSON objects ignore these thresholds and go through record reduction instead: a base budget of 32 selected records (the first 4 and the last 4, records carrying error or anomaly signals, numeric outliers, and a stable sample of the rest) plus a retrieval marker, with the complete original array written to Stash; record reduction requires Stash — without it, every record is kept. Subtrees nested deeper than the depth cap collapse into a truncation marker. See the [CLI reference](cli-reference.md) for the full rules and flags.

Per-path differences worth noting:

- Running `tokenless compress-response` standalone uses the CLI's own defaults (4,096-character strings, a 32-item head window plus an 8-item tail window, depth 8), overridable with `--truncate-strings-at`, `--truncate-arrays-at`, `--array-tail-preserve`, and `--max-depth`; see the [CLI reference](cli-reference.md).
- Codex and Qwen Code do not run response compression or TOON because their current PostToolUse contracts cannot replace the original model-visible output: Codex keeps the original and adds context only for classified environment failures, while Qwen Code passes through. See the adapter table below for what each integration provides.
- The OpenClaw plugin reads the same `tool_categories.json` lists to map each tool to a content origin (file content, command output, or API response), falling back to its built-in lists when that file is missing or invalid; Core then applies the matching thresholds. Its former `skip_tools` and `shell_tools` overrides have been removed and no longer control the adapter. See [Configuration and data privacy](configuration-and-privacy.md) for the current options.
- TOON encoding is a separate trigger decision: it runs only on payloads of at least 500 characters and only when the host slot accepts text, and it is adopted only when the encoded result is smaller than the current content.
- Git diff compression is enabled by default. Set `TOKENLESS_DIFF_COMPRESSION_ENABLED=0` in the agent process environment (or SDK `diff_compression_enabled=False`) to disable it. For complete Git diffs (`git diff`, `git show`, `git log -p`, standard inline `git format-patch`) and bare unified `diff -u` / `diff -ru` outputs when the slot accepts text, Stage 1 strips only producer-scoped, unambiguous outer presentation ANSI SGR framing losslessly while preserving literal escape bytes and valid `GIT binary patch` blocks in file content (requiring at least 1 estimated token saved, with no Stash write and no file folding, and passing colored Git diffs that retain residual SGR after outer framing cleanup — such as `+` sign-split, custom `color.diff.*`, or trailing-whitespace highlights — through intact); when Stash and recovery are available, Stage 2 cleans framing, colored `commit`/`tag` `--stat` bars, and uniform Git `+` sign-split framing (passing colored Git diffs through unchanged if residual SGR remains on any non-folded section or folded header), crops unchanged context in non-folded code files while preserving every changed line, commit preamble, combined merge section, and submodule, and independently folds eligible Tier-1 lockfiles/codegen/minified assets (`>= 30` body lines, excluding `.snap`/`.svg`/unmatched `vendor/`), `GIT binary patch` base85 streams, top-of-file generated-comment files (`>= 80` body lines), and large whole-file deletions (`deleted file mode`, `> 150` lines) behind per-file Stash keys (writing a top shared Stash for non-folded slices only when non-folded sections changed in Stage 2). Stage 2 is adopted only when it saves at least 16 estimated tokens net of wrapper text (and at least 32 tokens per folded file). When only the final hunk line lacks a trailing newline (such as host-trimmed `Bash` stdout), Stage 1 passes through while retrievable Stage 2 still compresses with the trailing suffix after the last change retained contiguously (or the final eligible file folded with its exact received bytes stashed) and `[End diff]` omitted (colored EOF lines still require a closing SGR reset and non-empty changed-line content).
- The Python SDK and AgentScope layers do not set these thresholds through Python configuration: compression thresholds, content detection, and TOON selection are Core behavior. Direct `TokenlessRuntime.compress_response` calls can still override the truncation limits per call. See the [Python SDK](../../../developer-guide/en/sdk/tokenless/index.md) and [AgentScope integration](../../../developer-guide/en/sdk/tokenless/agentscope.md) docs.

### Controlling search path sharing

Search path sharing is enabled by default for numbered API search records, recognized native shell searches, and pure path lists from commands or APIs. Set `TOKENLESS_SEARCH_PATH_SHARING_ENABLED=0`
in the agent process environment to disable it through the CLI. When unset it stays enabled;
`1`, `true`, and `yes` also enable it (case-insensitively); an empty value counts as unset, and
any other value disables it.
This setting is independent of `config.json`. Python SDK callers can disable it with
`TokenlessConfig(search_path_sharing_enabled=False)`; Rust callers set
`RuntimeConfig.search_path_sharing_enabled` to `false`. All entry points default to enabled.

The exact tool name `Grep` and shell commands recognized as native `grep` or `rg` use only
the search compressor, regardless of detected content type or `force_json`. Disabling search
path sharing, unsupported formats, and candidates without savings return the original output;
they never fall through to JSON, table, or log compression. Other tools retain their existing routes.
Numbered search records accept these recognized shell searches as well as API origin;
pure path lists also accept other command output. File content
and file reads skip the path-list strategy; existing file-read JSON, table, and log handling remains available.
Other non-file tool results can use the same Core capability regardless of tool name.

Pure lists need at least three POSIX paths with uniform LF or CRLF endings. The smaller view contains
a shared directory `base`, all `paths`, `line_ending`, and `trailing_newline` as compact JSON after a
fixed English header. Decode each path as `base` plus its entry, preserving order and duplicates;
join with `line_ending` and append it only when `trailing_newline` is true. No Stash or recovery call
is needed. Mixed output, blank lines, NUL separators, ambiguous formats, and candidates without net
byte and estimated-token savings pass through.

Direct native `find`, `grep`, and `rg` and calls behind the [built-in RTK prefixes](cli-reference.md#shell-rewriting)
keep the entire command, including compound commands, outside RTK rewriting. Nesting and shell
backslash-newline continuations are supported; custom `hooks.transparent_prefixes` are not inspected
and may still allow wrapped calls to be rewritten. Disabling path sharing retains the built-in protection so complete matches and paths remain
available for subsequent reads. Mixed or unprofitable native output may therefore remain uncompressed.
Whole-task savings depend on the workload; smaller search results do not guarantee lower total token use.

### pnpm install output

For recognized raw pnpm output reaching PostTool, BuildLog reports layout compaction
and progress reduction under the existing `build_log_reduction` label. Both can apply
to the same result. Layout compaction requires no recovery: it removes only a complete
recognized update box's borders/padding, an exact count-matched decorative bar after
`Packages: +/-N`, and repeated dependency-column wording when the whole category becomes smaller.
It preserves notification text, versions, links and commands; every dependency's
category, sign, name, version, available version, order and duplicates; package totals,
`done`, final duration and pnpm version. A missing `available` column means the input
printed no such annotation, not that the package has no update. This is semantic
`lossless` compaction, not byte-reversible reconstruction of the original layout.

Only complete LF records are eligible. After existing SGR color cleanup, any non-SGR
control, CRLF, bare CR or TAB suppresses the new pnpm transformations. The first
warning, script header or unknown body preserves the entire remaining suffix;
blank lines or later progress-looking text do not restart parsing. Incomplete boxes,
unsupported dependency syntax and ambiguous records stay unchanged.

With a supported recovery path and Stash, progress reduction can also omit the middle
of a run of at least nine consecutive progress records, keeping the first and last
two. Results containing omissions report `retrievable` under the same operation label.
Any counter decrease starts a new run; summaries and layout boundaries split runs
before rendering. Each omission must save characters and estimated tokens
including its actual recovery instruction. Retrieve restores the omitted SGR-cleaned
records. With recovery `none` (including OpenClaw and the AW Provider), only cleanup
and layout are eligible, with no Stash writes. Overall output must still be smaller.

`pnpm install` is not newly exempted from PreTool RTK rewriting; existing ownership,
status, origin and adapter size gates still apply. This is not universal pnpm-version
or script-output coverage, nor evidence of whole-task billing savings. The existing
Protocol v2 [CLI contract](cli-reference.md#compress) remains unchanged.

### Maven build output

Source builds with Maven BuildLog support compact recognized native Maven output
through the existing PostTool content route. Default and `--batch-mode` logs are
recognized independently of the command string and dependency-cache state. The
existing `build_log_reduction` operation reports `lossless`; this structural
compaction needs no recovery capability and never writes to Stash.

Detection requires related Maven records in a bounded sample: a plugin phase
followed by a recognized record, a complete module/test banner, or a build
outcome with its timing footer. The visible beginning within the head sample
budget must look like a log, optionally after a `$ ` prompt, a Maven `set -x`
trace (`mvn`, `mvnw`, `mvnDebug` or `mvnd`), a JVM option or known
HotSpot/access warning, a `mvn --show-version` header, or `[mvnd] ` startup
output; line-level timestamps are not stripped. Markdown-fenced lines cannot
supply Maven evidence, evidence windows never cross fences or sample gaps, and
tail-only evidence across a sample gap declines if a head fence stays open or a
tail fence appears; once unfenced strong evidence is present in the head, later
fences in build output do not disqualify the log. If the beginning falls outside
the sample budget, Maven detection declines. Downloads alone and isolated
scanning/outcome markers do not establish Maven context. Maven-style transfers
and CR redraws also do not count as Cargo or standalone Generic progress
evidence. Download-only fragments remain unchanged; within confirmed Maven
output they retain the compaction described below. CR-containing evidence is
excluded from structural detection, so CRLF-only output uses the other content
detectors, and Maven structural compaction currently supports LF records only.
This content heuristic cannot establish which process produced text that is
otherwise identical to a native log, and it intentionally drops reductions
previously obtained by treating Maven download-only fragments as Cargo or
Generic progress.

If no Maven edits can be planned, command/exit-anchored logs can still use the
existing Generic progress reduction when Stash and Shell/Tool recovery are
available, including strictly validated Maven transfer and CR redraw records
that remain inside an active Maven scope before any diagnostic, malformed record
or unknown text. Malformed CR redraws are never admitted as Generic progress.
That fallback reports `retrievable` and retains recovery instructions; without
recovery it preserves the original text after SGR cleanup. A selected Maven
layout stays lossless and is not combined with Generic omissions.

A compact block starts with `Maven templates` and a JSON header containing literal
strings and a row count. Each following line contains a zero-based template index
and TAB-separated fields. Reconstruct each original line by interleaving that
row's fields with its template literals, then appending LF. Rows retain their
original order and duplicates. This preserves module/plugin formatting, INFO
prefixes, test class and method names, counts, skips, durations and Reactor results.
Consecutive complete download records can also share repository and ordinary
HTTP(S) URL directory prefixes; every action, URL and completion receipt remains
present, including the batch-mode `[INFO] ` prefix. Downloads are never paired,
sorted or deduplicated. Reconstruction is byte-exact after existing SGR cleanup;
even decorative padding remains represented.

Only complete, recognized records are eligible. Each block is limited to 256
records and 64 KiB; an oversized block stays whole. At most 256 edits are applied
per result; once reached, completed edits are retained and the suffix stays intact.
A record exceeding 64 KiB closes only the current active scope rather than
suppressing Maven edits for surrounding valid blocks. CR-containing
records remain byte-for-byte unchanged after SGR cleanup, and compact blocks
never cross them. Strictly validated transfer redraws keep the current scope open without being compressed. Warnings,
exceptions, malformed records and unknown text close it; only a complete plugin
phase, module banner or three-line test banner can reopen it. Download-looking
text and blank lines cannot reopen an opaque scope. URLs with credentials, queries,
fragments or percent escapes are outside the initial download grammar and stay
unchanged. Already compacted results are left alone.

Each block and the complete candidate must save both characters and estimated
tokens. Runtime and adapter size, status, source and replacement guards still
apply: Tool Errors keep their original output unless the host supplies `exit_code` (opting into Level E1 passthrough or fact-guarded Level E2 compression). Maven commands retain their current
PreTool RTK behavior; this feature does not add a command-rewriting exemption or
invoke RTK from PostTool. Local corpus and adapter replay results are not evidence
of live-Agent, whole-task or billing savings.

### MSBuild console output

Tokenless compacts exact diagnostic repeats in MSBuild console output through
PostTool `build_log_reduction` with `lossless` recoverability. It recognizes
identical minimal-logger blocks and completed English or Simplified Chinese
build summaries, including a final host exit-status line. Each reference lists
one-based positions within the earlier matching diagnostics and records the
indentation of the repeated lines. A matching diagnostic uses an English
`warning` or `error` marker, an uppercase letter prefix followed by a numeric
code, and a bracketed path ending in `proj` or `.sln`. The suffix check
ignores ASCII case, but the entire path and message must match exactly
for a reference. The message text can be localized.
Messages such as `MSBUILD : warning MSB3277: …` and
`Fixture.proj : warning : …` count toward the totals but stay verbatim
and unnumbered. Each diagnostic in the summary, including compiler output,
needs a separate earlier copy with the same text and line ending apart
from leading spaces. If the summary repeats a diagnostic more often than
the build log, Tokenless adds no MSBuild references.
Copy each referenced diagnostic with its own line ending and
apply the recorded indentation. Diagnostic totals, elapsed time, exit status
and any summary with an unmatched diagnostic remain verbatim.
For a long build, the totals and elapsed time can identify a possible
summary even if the sample omits the build status. Tokenless checks the
status, counts and repeated diagnostics in the full log before adding
references.
Count a diagnostic once even if a logger adds a prefix such as `worker:`.
If an input line already starts with `[MSBuild repeats diagnostic lines`,
Tokenless adds no further MSBuild references to that input.

For a minimal logger, trailing blank lines are kept as written. If the host
removed the final newline, Tokenless checks the last diagnostic against the
original and leaves that line verbatim. An incomplete copy of a diagnostic
does not qualify for MSBuild references.

For `[MSBuild repeats diagnostic lines 1,3 with 2 leading spaces.]`, count earlier
warning and error records carrying a diagnostic code and a project suffix. Copy
the first and third records in order, replace their leading spaces with two
spaces, and keep each original line ending. This restores the stream after SGR
cleanup and requires no Stash. When MSBuild compaction yields no edit, any
other recognized log format can still use its regular compression path.

The minimal logger can also follow one command line beginning with
`$ `, `+ ` or `++ ` and invoking `msbuild`, `MSBuild.exe` or `dotnet msbuild`.
Tokenless keeps that line and checks the two diagnostic blocks separately.

### Gradle build output

Recognized successful Gradle output compacts repeated task headers through the
existing PostTool content route under `build_log_reduction` (`lossless`), without
requiring recovery or writing to Stash. A compact block starts with
`Gradle templates (id<TAB>fields; interleave with literals): ` and a JSON header of
template literals and row count; interleaving each row's TAB-separated field with its
template literals restores every task path, duplicate, order, and status (`executed`,
`UP-TO-DATE`, `FROM-CACHE`, `SKIPPED`, `NO-SOURCE`) after SGR color cleanup.

`> Task :... FAILED` headers, compiler or build warnings, deprecations, and stack
traces remain plain text in place. CRLF-only output, non-SGR control characters,
Markdown-fenced snippets, and blocks without net character and estimated-token
savings stay unchanged; if no Gradle layout edits apply, command/exit-anchored logs
can still use retrievable Generic progress reduction when Stash and recovery are
available. Tool Errors keep their original output unless the host supplies `exit_code` (opting into Level E1 passthrough or fact-guarded Level E2 compression), and PreTool RTK rewriting is
unchanged.

### CTest output

Recognized successful CTest output compacts contiguous non-failing test-progress runs through the existing PostTool content route under `build_log_reduction` (`lossless`), without requiring recovery or writing to Stash. A compact block starts with `CTest templates (kind<TAB>fields; SP/SK/SD=start+result, P/K/D=result, s/S=start, B=blank): ` and a JSON header of fixed counts, column widths, and shared `/` or `::` test-name prefixes; expanding each row reconstructs serial `Start`/`Result` pairs (`SP`, `SK`, `SD`), `-j` parallel interleaved streams (`s`/`S` plus `P`/`K`/`D`), dot-leader columns, status suffixes (`   Passed`, `***Skipped`, `***Not Run (Disabled)`), and elapsed times after SGR color cleanup.

`***Failed`, `***Timeout`, `***Exception: ...`, `***Not Run`, assertion failures, unpaired `Start` lines, `\t`-indented `The following tests FAILED:` / `did not run:` summaries, CRLF-only output, non-SGR control characters, Markdown-fenced snippets, and blocks without net character and estimated-token savings remain verbatim. If no CTest layout edits apply, command/exit-anchored logs can still use retrievable `Generic` progress reduction when Stash and recovery are available; Tool Errors keep their original output unless the host supplies `exit_code` (opting into Level E1 passthrough or fact-guarded Level E2 compression), and PreTool RTK rewriting is unchanged.

### CMake and Ninja build output

Recognized successful Ninja (`[k/N] <action>`) and non-verbose CMake Unix Makefiles (`[PPP%] <action>`) build-progress output compacts contiguous compilation, linking, symlink, target-completion, code-generation, and Qt AutoMOC/UIC/RCC lines through the existing PostTool content route under `build_log_reduction` (`lossless`), without requiring recovery or writing to Stash. A compact block starts with `CMake/Ninja templates (id<TAB>fields; interleave with literals): ` and a JSON header of template literals and row count; interleaving each row's step or percentage field and target stem with its literal template restores every step, dynamic `/total`, space-padded percentage, target path, and extension suffix in order after SGR color cleanup.

`FAILED:`, `ninja: build stopped:`, custom `[k/N]` / `[PPP%]` counter steps, compiler warnings/errors/notes, source snippets, CRLF-only output, non-SGR control characters, Markdown-fenced snippets, and blocks without net character and estimated-token savings stay verbatim in place. Handwritten short `Makefile` output keeps its existing `Make` route, while `VERBOSE=1`, `ninja -v`, and GNU Make `V=1` compiler invocations are compacted by the same unified `BuildSteps` Stage 1 planner across disjoint blocks; when Stash and recovery are active, mixed logs keep retrievable routine omission (scored formats such as `Make` or `Cargo`, plus command/exit-anchored `Generic` progress) outside compacted template blocks, custom counter steps, Markdown fences, and non-SGR control lines, and combined configure-and-build logs whose head declines `BuildSteps` detection likewise retain anchored `Generic` reduction. Tool Errors keep their original output unless the host supplies `exit_code` (opting into Level E1 passthrough or fact-guarded Level E2 compression), and PreTool RTK rewriting is unchanged.

### C/C++ compiler invocation output

Recognized CMake `VERBOSE=1`, Ninja `-v`, and native GNU Make `V=1` compiler invocation output (matching `cc`, `gcc`, `c++`, `g++`, `gcc-<N>`, `g++-<N>`, `clang`, `clang++`, `clang-<N>`, and `clang++-<N>`, with `-MQ`/`-MT`/`-MF` dependency flags) compacts contiguous `-c` compile commands together with block-paired `[PPP%] Building ...` / `CC` / `CXX` / `AS` label lines through the existing PostTool content route under `build_log_reduction` (`lossless`), without requiring recovery or writing to Stash; leading counter-prefixed custom or codegen steps (such as `[1/N] cd ... && /usr/bin/cmake -E ...`) stay verbatim while allowing subsequent compile invocations to establish detection, and mixed logs carrying both non-verbose Ninja/CMake progress and verbose `-c` blocks are partitioned cleanly by the unified `BuildSteps` Stage 1 planner (`ninja -v` never merges into `[PPP%]` progress, and pure `[PPP%]` progress abutting Make `VERBOSE=1` peels into `CMake/Ninja templates` blocks). For verbose GNU Make `V=1` / `VERBOSE=1` compile logs that previously fell into retrievable (`Stash`) omission on `Make` or `Generic`, this lossless layout path trades slightly higher raw token count for immediate in-place exact reconstruction without Stash writes or retrieval round-trips. A compact block starts with `C/C++ compile templates (id<TAB>fields; interleave with literals): ` and a JSON header of template literals (with cost-aware directory buckets and common path prefixes) and row count; interleaving each row's step or percentage field and varying target/source path segments with its literal template restores every command line in order after SGR color cleanup.

`FAILED:`, `ninja: build stopped:`, `make[N]: ***`, compiler warnings/errors/notes, source snippets, launcher-wrapped invocations (`ccache`, `sccache`), target-triple binaries (such as `x86_64-linux-gnu-gcc`), commands containing shell metacharacters, handwritten short `Makefile` logs (kept on `Make`), non-verbose CMake/Ninja progress (rendered under `CMake/Ninja templates`), CRLF-only output, non-SGR control characters, and Markdown-fenced snippets stay out of compile template compaction; lines exceeding 4 KiB or 64 KiB close only the current active scope rather than disabling Stage 1 template edits for surrounding valid blocks, and blocks without net character and estimated-token savings stay unchanged in lossless mode. When Stash and recovery are active, mixed logs keep retrievable routine omission (scored formats such as `Make` or `Cargo`, plus command/exit-anchored `Generic` progress) outside compacted compile blocks, unhandled counter steps, Markdown fences, and non-SGR control lines, while retaining existing `Make` bare-compiler routine classification (`cd <dir> &&` and absolute-path chained invocations stay unomitted, whereas qualifying runs of bare `cc`/`gcc`/`clang`/`c++`/`g++` lines—including runs exceeding the 4 KiB/64 KiB Stage 1 template limits—still retain existing `Make` retrievable fallback behavior). Tool Errors keep their original output unless the host supplies `exit_code` (opting into Level E1 passthrough or fact-guarded Level E2 compression), and PreTool RTK rewriting is unchanged.

### CSV/TSV compaction preserves complete tables

Successful CSV/TSV tool results can be compacted when the host can replace output with text.
File-origin results, failed tools, RTK-optimized output and Retrieve output pass through.
A supported table has a header and at least two equal-width data rows with an unambiguous
comma or tab delimiter. Malformed quoting, ambiguous delimiters, single-column text, Markdown
and fixed-width tables are not compressed by this compressor.

Compaction preserves every cell string and row/column order, including duplicate rows,
empty cells, duplicate headers, leading zeros and large numeric strings. It removes
unnecessary quoting and normalizes record separators to LF without changing line endings
inside cells. No final record separator is appended, so an existing trailing separator may
be removed even when that is the only formatting change. This preserves cells, not the
original bytes, and does not guarantee unchanged model reading accuracy.

Empty fields retain their original quoting. With its default CSV null marker, PostgreSQL
`COPY` reads the middle field of `1,,west` as `NULL` and that of `2,"",west` as an empty
string. Python's `csv.QUOTE_NOTNULL` makes the same distinction.

The complete candidate is applied only when both character count and estimated token count
decrease; otherwise the original is returned unchanged. There is no percentage savings
threshold. The estimate does not guarantee savings with every model tokenizer.

Tables are never sampled or reduced, regardless of size or recovery availability. Table
compaction does not write Stash, emit an incomplete-table notice, or require Retrieve before
enumeration or calculations. Applied compaction reports `lossless` and `tabular_compaction`.
Historical table originals already in Stash remain retrievable under the existing
expiry and authorization rules; new table compactions do not store original formatting.

### Native Grep keeps every received match

On Claude Code 2.1.121 or newer, native Grep content results can share repeated file paths.
A `File="..."` heading supplies the full path for the following `line:text` rows, until the next
file heading. All received records, source text, whitespace and line endings are retained.
The view is used only when it is smaller; it needs no Stash entry or retrieval command.

The compressor supports no-context `path:line:text` listings with at least three records
and paths without colons, plus the pure path lists described above. Count, empty, single-file
`line:text`, and unsupported outputs pass through. Recognized Bash `grep` and `rg` commands
run natively and share this search-only PostTool route. File-read policy is unchanged. Grep may already
have applied a host limit before Tokenless receives the result; path sharing does not recover
those missing matches. Lower first-result size does not guarantee lower total task cost.

### Reversible compression is conditional

Active response and schema truncation stash the removed payload in
`~/.tokenless/stash.db` by default and add a marker such as:

```text
<<tokenless:0123456789abcdef01234567>>
```

The payload can be recovered locally through the trusted `tokenless retrieve` command. Supported
CLI adapters put that exact command in the Marker and let the model run it through an existing
shell tool; they enable recoverable compression only when bare `tokenless` is resolvable on the
shell `PATH`. DSH also requires that command to resolve to the same executable selected for its Core
call. AgentScope instead authorizes its static retrieval Tool against the model's current
`visible_markers` set. The old stateless MCP server was removed because it had no trustworthy
model-visibility context. Recovery is unavailable when:

- `--no-stash` was used.
- Compression was running in dry-run mode.
- The Stash database was unavailable or a write failed.
- The entry exceeded its TTL.
- The 10,000-live-entry capacity evicted an older entry.
- The caller uses a different Stash database path.
- In DSH, bare `tokenless` is missing from a stable absolute `PATH` entry or resolves to a different
  executable than `tokenlessBin`/`TOKENLESS_BIN`.

JSON response compression retains diagnostic-named fields, `null`, and empty values. Stash does not make every compression domain reversible: removed schema `title`/`examples` and Markdown formatting are not stored for retrieval. Validate critical payloads with representative data before enabling active compression.

### Processing errors usually fail open

Compression and rewrite hooks normally return no modification when `tokenless` is missing
or compression provides no savings. For Protocol v2 `compress`, normal non-application outcomes
return a result with exit code `0`; malformed transport exits `2`, while a missing RTK launcher, unauthorized
Retrieve, Stash failure, and Pipeline failure exit `1` without response JSON. A `pre_tool` rewrite
that exceeds 5 seconds also emits no response JSON; see the [CLI reference](cli-reference.md). Tool Ready is
hard-disabled before its legacy check, repair, and blocking logic. Post-tool environment-error
attribution (`[tokenless:env]`) is also retired.

Command rewriting also changes the shell command submitted by the host. Most adapters replace the command input directly; Hermes (`TOKENLESS_HERMES_PRETOOL_RTK=1`) and DSH (`rtkEnabled: true`) default PreTool RTK to off and, when opted in, block the first call to suggest the rewritten command for retry. Validate important command workflows as well as compressed output.

## Supported Agent adapters

| Agent product | Integration | Current code path |
|-----------|-------------|-------------------|
| cosh | Extension | Hard-disabled Tool Ready, rewrite, Schema; Cosh-NG replaces eligible pipeline output and supports Marker command recovery, while legacy Copilot Shell passes post-tool output through |
| OpenClaw | Plugin | Hard-disabled Tool Ready, `exec` rewrite with explicit `post_tool_replacement` reporting, live result replacement (including `exit_code`-backed error logs), optional TOON, static `tokenless_retrieve`; no Schema |
| Hermes | Plugin | Hard-disabled Tool Ready, opt-in PreTool block-and-retry rewrite (`TOKENLESS_HERMES_PRETOOL_RTK=1`), terminal/error result replacement with Core-selected TOON, Marker command recovery; no Schema |
| Qoder | Plugin | Hard-disabled Tool Ready, rewrite, response pipeline and Marker command recovery through `updatedToolOutput`; no Schema |
| Claude Code | Marketplace plugin | Hard-disabled Tool Ready, Bash rewrite, response replacement and Marker command recovery on Claude Code 2.1.121 or later; conditional TOON; no Schema |
| Codex | Plugin | Hard-disabled Tool Ready & retired PostTool environment diagnostics, RTK rewrite; no response/TOON replacement or Schema |
| OpenCode | Plugin | Hard-disabled Tool Ready, Bash rewrite, tool-output replacement with response + TOON, `exit_code` forwarding, Marker command recovery, Schema |
| Qwen Code | Extension | Hard-disabled Tool Ready, rewrite; current host lacks post-tool replacement and skips the declared BeforeModel event |
| DeepSeek Harness | Native plugin | Opt-in PreTool RTK (`rtkEnabled: true`), single-text & replaceable command-error result replacement, and Marker command recovery; no Schema |

## Supported Agent development frameworks

| Framework | Integration | Current code path |
|-----------|-------------|-------------------|
| AgentScope | In-process Python middleware | Replaces successful final tool responses and exposes a marker-scoped retrieval Tool through a separate Python package |

## Find documentation by task

| I want to | Document |
|-----------|----------|
| Install and verify for the first time | [Quick Start](index.md) |
| Install via npm, curl, or Skill | [Quick Start · Install Tokenless](index.md#install-tokenless) |
| Build the standalone CLI from source | [This page · Build the standalone CLI from source](#build-the-standalone-cli-from-source) |
| Use the in-process Python SDK | [Python SDK](../../../developer-guide/en/sdk/tokenless/index.md) |
| Integrate AgentScope | [AgentScope SDK integration](../../../developer-guide/en/sdk/tokenless/agentscope.md) |
| Connect an Agent product | [Agent integration](framework-integration.md) |
| Compress or retrieve manually | [CLI reference](cli-reference.md) |
| Understand when compression triggers and what the thresholds are | [This page · Compression trigger conditions and thresholds](#compression-trigger-conditions-and-thresholds) |
| Inspect savings or content changes, or run a dual comparison | [Measuring savings](measuring-savings.md) |
| Change settings or understand local data | [Configuration and data privacy](configuration-and-privacy.md) |
| Fix missing statistics, adapter, or Stash issues | [Troubleshooting](troubleshooting.md) |
| Diagnose missing schema-compression records | [Troubleshooting · Schema compression produces no statistics](troubleshooting.md#schema-compression-produces-no-statistics) |
| Upgrade or uninstall | [Troubleshooting · Upgrade and uninstall](troubleshooting.md#upgrade-and-uninstall) |

## Recommended rollout

1. Complete the [Quick Start](index.md) with non-sensitive test data.
2. Record a dry-run baseline for the same task.
3. Enable active compression and compare both output quality and savings.
4. Confirm that local-data and SLS behavior meets your requirements.
5. Enable the adapter for production agents.

The `tokenless --help` output from the installed version is the final authority for CLI and configuration behavior.
