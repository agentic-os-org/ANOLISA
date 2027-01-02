# Token-Less

[中文版](README_zh.md)

**LLM token optimization toolkit** — content-aware compression + command rewriting + fact-guarded error-log compression.

Token-Less combines complementary strategies to minimize LLM token consumption:

- **Lifecycle-aware Compression** — Protocol v2 owns BeforeModel schema handling, PreTool RTK rewriting, PostTool routing, and authorized Retrieve; the PostTool Pipeline compresses JSON, CSV/TSV tables, supported search listings, and recognized build/test command logs.
- **TOON Context Compression** — Encodes JSON responses to TOON (Token-Oriented Object Notation) format via the `toon-format` library linked into `tokenless`, reducing syntax overhead for suitable structured data.
- **Command Rewriting** — Integrates [RTK](https://github.com/rtk-ai/rtk) to filter and rewrite CLI command output, eliminating noise that would otherwise waste 60–90% of tokens.
- **Tool Ready (legacy, hard-disabled)** — Its pre-call dependency checks are retained in source but unconditionally bypassed while the readiness model is redesigned.

The bundled RTK 0.49.0 preserves native `grep -l` / `-m` semantics, rewrites pipelines
conservatively, and leaves `sudo` commands unchanged. RTK recovery hints use `tokenless rtk recall`; retained output is scoped to the host OS user,
not isolated by Tokenless tenant or session.
See [bundled RTK commands](../../docs/user-guide/en/tokenless/cli-reference.md#bundled-rtk-commands)
for flag migration, pipeline behavior, and output recovery.

Agent adapters are available for:

- **OpenClaw plugin** — delegates PreTool RTK rewriting and PostTool optimization to Protocol v2 Core, with conversation-scoped static-tool recovery.
- **copilot-shell hook** — intercepts Shell commands via a PreToolUse hook and delegates to RTK for command rewriting + output filtering.
- **Hermes Agent plugin** — model-bound terminal and error-output optimization delegated to Core, with opt-in block-and-suggest command rewriting (`TOKENLESS_HERMES_PRETOOL_RTK=1`) and Marker-directed recovery through its shell tool.
- **Qoder CLI plugin** — registered but hard-disabled Tool Ready, command rewriting, response compression, and Marker-directed recovery via Qoder's native hook system.
- **Claude Code plugin** — RTK command rewriting, response/TOON compression, Marker-directed recovery, and registered but hard-disabled Tool Ready via Claude Code's official plugin marketplace.
- **Codex plugin** — RTK command rewriting, retired PostTool environment diagnostics, and registered but hard-disabled Tool Ready via Codex's native hook system.
- **OpenCode plugin** — response/TOON compression, Marker-directed recovery, registered but hard-disabled Tool Ready, and command rewriting via OpenCode's V1 local plugin API; Schema passes through without static recovery authorization.
- **Qwen Code extension** — command rewriting and registered but hard-disabled Tool Ready; current host releases cannot replace post-tool output and skip the declared schema event.
- **QwenPaw plugin** — schema compression, RTK command rewriting, response/TOON compression, and static-tool recovery through an AgentScope middleware registered by QwenPaw's plugin system; the plugin embeds the `anolisa_tokenless` wheel in-process.
- **DeepSeek Harness plugin** — native response and command-error compression, opt-in RTK retry suggestions (`rtkEnabled: true`), and Marker-directed recovery through DSH's tool lifecycle.
- **Command Code mod** — RTK command rewriting, response/TOON compression, Marker-directed recovery, and registered but hard-disabled Tool Ready through Command Code's ModApi tool hooks.

For framework developers, the Python SDK has a framework-neutral layer and an **AgentScope-specific
layer**. Together they cover schema compression, RTK rewriting, response compression, TOON,
retrieval, and attribution.

The SDK, QwenPaw, and AgentScope inherit the same compression environment switches as the CLI;
explicit `TokenlessConfig` arguments take precedence. Diff cropping is enabled by default. See
[compression coverage and protocol limits](../../docs/user-guide/en/tokenless/framework-integration.md#compression-coverage-and-protocol-limits)
for the remaining host restrictions.

Maven output reaching PostTool can share repeated literal templates and download URL
prefixes without Stash while retaining every record. See [Maven build output](../../docs/user-guide/en/tokenless/index.md#maven-build-output)
for scope boundaries, output reconstruction and validation limits.

Gradle output reaching PostTool can share repeated task suffixes and module path
prefixes without Stash while preserving failed tasks, warnings, and record order. See
[Gradle build output](../../docs/user-guide/en/tokenless/index.md#gradle-build-output)
for scope boundaries, output reconstruction, and validation limits.

CTest output reaching PostTool can share repeated `/` and `::` test-name prefixes and
dot-leader padding across both serial `Start`/result blocks and `-j` parallel interleaved
streams without Stash while preserving failing tests, diagnostics, summaries, and record
order. See [CTest output](../../docs/user-guide/en/tokenless/index.md#ctest-output) for
scope boundaries, output reconstruction, and validation limits.

Ninja (`[k/N]`) and non-verbose CMake Unix Makefiles (`[PPP%]`) build progress reaching
PostTool can share repeated action verbs, directory paths, and file suffixes without Stash
while preserving compiler diagnostics, failures, and record order. See
[CMake and Ninja build output](../../docs/user-guide/en/tokenless/index.md#cmake-and-ninja-build-output)
for scope boundaries, output reconstruction, and validation limits.

C/C++ compiler invocation streams from CMake (`VERBOSE=1`), Ninja (`-v`), and native GNU Make
(`V=1`) across GCC and Clang reaching PostTool can also share repeated command flags,
directory prefixes, and target suffixes without Stash while preserving diagnostics, failures,
and handwritten short `Makefile` routing. See
[C/C++ compiler invocation output](../../docs/user-guide/en/tokenless/index.md#cc-compiler-invocation-output)
for scope boundaries, output reconstruction, and validation limits.

## Features

| Capability | Savings indicator | Details |
|---|---|---|
| Schema compression | 47.3% on reference fixture | Compresses OpenAI Function Calling tool schemas |
| Content-aware response compression | workload-dependent | Routes successful JSON through `JsonCompressor`; complete candidates retain all fields and empty values; those saving at least 15% take priority, while recoverable record arrays can be reduced to a 32-record base budget |
| Build-log compression | workload-dependent | Cleans SGR colors and reduces retrievable routine progress in recognized Cargo, pytest, unittest/Django, npm/Jest, Vitest, pnpm, Go, Make/C, and generic command logs; pnpm also compacts recognized notification, dependency-list and decorative-bar layouts without recovery, retaining all task-relevant facts |
| Search path sharing | workload-dependent | Enabled by default: API search records and recognized native shell searches share consecutive paths; pure path lists from commands or APIs share a directory prefix, retaining every received path and byte. File reads skip the path-list strategy. Disable with `TOKENLESS_SEARCH_PATH_SHARING_ENABLED=0` or SDK `search_path_sharing_enabled=False` |
| Git Diff compression | workload-dependent | Enabled by default; disable with `TOKENLESS_DIFF_COMPRESSION_ENABLED=0` or SDK `diff_compression_enabled=False`; handles Git diffs (`git diff`, `git show`, `git log -p`, inline `git format-patch`) and bare unified `diff -u` / `diff -ru`. Stage 1 losslessly strips unambiguous outer framing ANSI without Stash (colored Git diffs with residual SGR after outer framing cleanup pass through intact); Stage 2 preserves all changed lines, reduces distant context per hunk, and provides original recovery. Stable whole-Agent token savings have not been established |
| Mixed-content region compression | workload-dependent | Skips recognized source code. Opt in with `TOKENLESS_MIXED_CONTENT_ENABLED=1`; recognizes explicitly bounded typed regions — fenced `json`/`csv`/`tsv` code blocks and bracket-balanced bare JSON documents — in tool outputs that are neither a whole structured document nor handled by another domain, and compresses each region with the same compressor and policy as the standalone route. Surrounding text stays byte-for-byte, a region the compressor rejects stays verbatim, and a JSON region that selects TOON has its fence label updated. Disabled by default |
| HTML page rendering | workload-dependent | Enabled by default: renders complete HTML documents from commands or APIs as Markdown, removes only enumerated non-content elements (scripts, styles, navigation, banners, footers, asides, form controls, media embeds) with counts in the view header, and provides original recovery; HTML inside JSON string values from the same sources renders supported rich-text subtrees in place as hybrid Markdown while preserving inline `<svg>`, JSON data `<script>` payloads, `data-*`/`aria-*` attributes, form state, and other local HTML semantics in place, keeping the JSON structure and rejecting values with hidden or illegible text or executable/external hazards; disable with `TOKENLESS_HTML_EXTRACTION_ENABLED=0` or SDK `html_extraction_enabled=False`; file reads pass through |
| Browser snapshot re-encoding | workload-dependent | Enabled by default: losslessly re-encodes Playwright MCP accessibility snapshots from commands or APIs as TSV record tables, prunes redundant `cursor=pointer` on interactive roles, and shares repeated URL prefixes behind a legend only when characters and estimated tokens both decrease; wrappers, trailers, and every ref stay intact, unparseable input passes through whole, and the complete original stays retrievable through Stash. chrome-devtools-mcp uid snapshots are recognized but passed through unchanged, because their raw-quote serialization has no explicit record boundaries and cannot be decomposed losslessly; disable with `TOKENLESS_BROWSER_SNAPSHOT_ENABLED=0` or SDK `browser_snapshot_enabled=False`; file reads pass through |
| CSV/TSV table compression | workload-dependent | Preserves every cell and row/column order while compacting quoting and record separators; returns the original when there is no benefit. No row sampling or Stash writes. Requires a text replacement slot; file reads pass through |
| Reversible compression (stash) | — | Omitted record collections and bounded values are stashed; supported agents run `tokenless retrieve HASH` or call their static Retrieve Tool when full data is needed |
| TOON context compression | 17.6% on reference response | Encodes JSON to TOON format for LLMs; since TOON spec v4.4 this also covers nested record arrays and objects keyed by ID, which previously encoded larger than compact JSON |
| Command rewriting | 60–90% | Filters CLI output via RTK (70+ commands supported); recognized build/test commands and direct or built-in-wrapper `find`, `head`, `tail`, `grep`, and `rg` invocations keep the entire command native, even when search path sharing is disabled; custom RTK wrapper prefixes are outside this protection |
| Tool Ready | reduces retry waste | Legacy pre-call check, auto-fix, and blocking; hard-disabled |
| OpenClaw plugin | — | RTK ✅, live PostTool ✅, static Retrieve ✅ with a conversation UUID; Schema unavailable |
| copilot-shell hooks | — | Tool Ready ⛔ hard-disabled, Command rewriting ✅; Cosh-NG supports response compression and Marker-command recovery, while legacy copilot-shell passes PostTool through; Common BeforeModel passes schemas through without authorized Retrieve |
| Hermes Agent plugin | — | Tool Ready ⛔ hard-disabled, Opt-in PreTool command rewriting (`TOKENLESS_HERMES_PRETOOL_RTK=1`), response/error-output/TOON ✅, Marker-command recovery ✅, Schema unavailable |
| Qoder CLI plugin | — | Tool Ready ⛔ hard-disabled, Command rewriting ✅, Response compression ✅, Marker-command recovery ✅ |
| Claude Code plugin | — | Tool Ready ⛔ hard-disabled, Command rewriting ✅, Response compression ✅, TOON ✅, Marker-command recovery ✅ on Claude Code 2.1.121 or newer |
| Codex plugin | — | Tool Ready ⛔ hard-disabled, PostTool diagnostics ⛔ retired, Command rewriting ✅, Response compression — protocol-blocked |
| OpenCode plugin | — | Tool Ready ⛔ hard-disabled, Command rewriting ✅, Schema passthrough, Response compression ✅, TOON ✅, Marker-command recovery ✅ |
| Qwen Code extension | — | Tool Ready ⛔ hard-disabled, Command rewriting ✅, Response/Schema replacement unavailable in current host |
| QwenPaw plugin | — | Schema compression ✅, Command rewriting ✅, Response compression ✅, TOON ✅, Retrieve Tool recovery ✅ |
| DeepSeek Harness plugin | — | Opt-in RTK retry suggestions (`rtkEnabled: true`), Response & error compression ✅, Marker-command recovery ✅ |
| Command Code mod | — | Tool Ready ⛔ hard-disabled, Command rewriting ✅, Response compression ✅, TOON ✅, Marker-command recovery ✅, Schema unavailable in the host |
| AgentScope framework integration | — | Schema ✅, RTK ✅, Response ✅, TOON ✅, Retrieval ✅ |
| Zero runtime deps | — | Pure Rust, single static binary |

pnpm layout compaction retains notification text, all dependency facts, package counts
and completion information without recovery; only omitted progress needs Stash/retrieve.
Warnings, scripts and unknown text stop pnpm parsing for the remaining suffix.
This does not exempt `pnpm install` from PreTool RTK rewriting: it applies only to raw
output reaching PostTool under the existing ownership rules. See
[pnpm install output](../../docs/user-guide/en/tokenless/index.md#pnpm-install-output).
Layout compaction and progress reduction can coexist and share the existing
`build_log_reduction` label; `recoverability` distinguishes `lossless` layout-only
output from `retrievable` omissions. Protocol v2 and SDK enums remain unchanged.

The schema, response, and TOON figures above are isolated results on the
repository's committed reference fixtures; they are neither a
production range nor additive. Compression depends on payload size and shape,
formatting overhead, removable schema metadata, configured thresholds, and the share of tool data in the
session. Short or already compact payloads may save only a few percent or pass
through unchanged. See [Measuring Tokenless Savings](../../docs/user-guide/en/tokenless/measuring-savings.md#run-the-repository-reference-workload)
for the exact inputs, command, full output, and limitations.

PostTool leaves the entire JSON response unchanged when its parser cannot preserve a numeric value. Otherwise, compaction and record reduction can proceed; Core selects TOON only when decoding it recovers the same retained values and types.

## Applicable Scenarios & Expected Effects

tokenless optimizes the tool-related content it handles—tool schemas, tool/API
responses, and supported shell output—before it enters the LLM context. It does
not touch model reasoning or conversation history. The payoff depends heavily
on the share and shape of that content in the session.

### Where it pays off

| Workload | Primary strategy | Why |
|----------|-----------------|-----|
| Shell-heavy (build/test/triage) | Build-log compression + RTK | Recognized build/test commands keep their native output for PostTool compression; other supported shell commands use RTK |
| API/fetch-heavy (REST, web_fetch) | Response compression + TOON | Compaction and TOON reduce formatting and syntax overhead while retaining all fields and empty values |
| Agents with many tools | Schema compression | Many Function Calling definitions carry verbose descriptions and removable metadata |
| Long responses that must stay faithful | Reversible compression (Stash) | Truncated content is `retrieve`-able end-to-end lossless; thresholds can be tightened safely |

### Where it pays little or doesn't apply

- **Chat-heavy / few tool calls**: tool-response share is tiny, overall savings approach 0.
- **No fixed minimum payload**: `compress-schema` and `compress-response` build a
  candidate for every accepted valid JSON input. In active mode, they emit it only
  when its estimated token count is strictly lower than the original. A small input
  with removable content can still compress, while a larger already-compact input can
  pass through unchanged; the CLI writes the reason to stderr and records no stats.
  In dry-run mode, the CLI always emits the original and may record a smaller candidate
  as a predicted saving.
- **Model inference tokens / billed tokens**: outside what tokenless touches.

### Estimating the effect

> The shares below are **illustrative estimates** that vary widely by task, not measured constants.

| Session component | Typical share | tokenless can optimize |
|-----------|-------------|----------------------|
| LLM reasoning output (text generation) | ~35% | ❌ Not involved |
| LLM input (system prompt + conversation history) | ~40% | ❌ Not involved |
| Tool call arguments | ~5% | ❌ Not involved |
| **Tool responses (API returns + command output)** | **~20%** | **✅ Optimization scope** |

**Actual savings rate = reported compression rate × tool response share**

Example: dashboard shows 60% compression rate, but if tool responses account for 20% of total consumption, the actual savings rate is 60% × 20% = **12%**. This is why savings feel "lighter than a feather" in experiments consuming 15 million tokens — tokenless only optimizes the ~3 million tokens of tool responses.

> Recoverable omissions include an optional action: `If needed, run in shell: tokenless retrieve HASH`. AgentScope instead sees `If needed, call tool tokenless_retrieve with hash_or_marker=HASH` (using its configured static Tool name). Recovery returns the saved payload while it remains in Stash; it costs additional tokens and is not required for every omission. Historical `<<tokenless:HASH>>` markers remain readable but are no longer generated. Use `TOKENLESS_COMPRESSION_ENABLED=0/1` dual runs to compare real savings.
> See [user manual](../../docs/user-guide/en/tokenless/index.md) for per-strategy trigger conditions.

## Architecture

```
Token-Less/
├── crates/tokenless-schema/   # BeforeModel tool-schema compressor
├── crates/tokenless-ccr/      # Reversible compression stash (Compress-Cache-Retrieve)
├── crates/tokenless-runtime/  # Lifecycle API and Runtime-owned PostTool pipeline
├── crates/tokenless-protocol/ # Versioned adapter contract and token estimator
├── crates/tokenless-compressors/ # JSON, tabular, and build-log compressors
├── crates/tokenless-cli/      # CLI binary: `tokenless` command (env-check, compress, retrieve, stats)
├── python/tokenless/          # PyO3 package: `anolisa_tokenless`
├── python/agentscope/         # Pure-Python AgentScope integration package
├── adapters/tokenless/        # FHS bundle for Agent plugins, hooks, and extensions
│   ├── manifest.json            # Adapter manifest for supported Agent products
│   ├── common/                  # Shared: hooks, spec, env-fix, commands, cosh-extension
│   │   ├── hooks/               # copilot-shell hooks (tool-ready + rewrite + compression)
│   │   ├── cosh-extension.json  # copilot-shell extension manifest (references common/hooks/)
│   │   ├── tool-ready-spec.json # Dormant legacy dependency specification
│   │   ├── tokenless-env-fix.sh # Auto-fix script for missing deps
│   │   └── commands/            # Hook command configs
│   ├── openclaw/                # OpenClaw plugin + agent scripts
│   ├── hermes/                  # Hermes Agent plugin + scripts
│   ├── qoder/                   # Qoder CLI plugin + scripts
│   ├── claude-code/             # Claude Code plugin + marketplace + hooks
│   ├── codex/                   # Codex plugin + scripts
│   ├── opencode/                # OpenCode local plugin + scripts
│   ├── cmd/                     # Command Code mod + scripts
│   ├── qwenpaw/                 # QwenPaw plugin (AgentScope middleware) + scripts
│   └── dsh/                     # Native DeepSeek Harness bundle
├── third_party/rtk/           # RTK vendored source (justfile clone+patch from GitHub)
├── third_party/patches/      # Patches for vendored third_party sources
├── Makefile                   # Unified build system
└── scripts/                    # Helper scripts
```

## Quick Start

Install the published component with the ANOLISA CLI:

The install script places `anolisa` in `~/.local/bin`, and a user-mode
Tokenless installation places `tokenless` in that same
directory. Export it once if the current shell has not picked it up yet.

```bash
curl -fsSL https://get.agentic-os.sh | bash

# Make the default install directory available in this shell
export PATH="$HOME/.local/bin:$PATH"
anolisa --version
anolisa install tokenless
tokenless --version
```

Alinux users with the YUM repository configured may install the RPM instead:

```bash
sudo yum install anolisa tokenless
sudo anolisa --install-mode system adopt tokenless
```

Installing the CLI from the same YUM repository makes it available on sudo's
system path. `adopt` then records the directly installed RPM in system state so
adapter commands can use its component contract.

Two further public routes install the CLI on their own, without an anolisa
component record. The npm route ships the prebuilt `tokenless` binary plus
the bundled Agent adapters and needs Node.js 16.7+, the release
`fs.cpSync` arrived in and the one the package postinstall requires. The curl route
is a standalone installer that prefers npm and builds from source instead. The
method is chosen before npm runs (npm missing, musl Linux, or
`TOKENLESS_FORCE_BUILD=1`); once `npm install` has been invoked the installer does
not switch method automatically, because npm's exit status cannot prove its
postinstall left no framework registration behind:

```bash
npm install -g anolisa-tokenless

curl -fsSL https://raw.githubusercontent.com/alibaba/anolisa/main/src/tokenless/scripts/install.sh | bash
```

Because neither registers the component, `anolisa adapter enable` does not
apply to them; enable a framework with its bundled script under
`~/.local/share/anolisa/adapters/tokenless/<framework>/scripts/install.sh`
instead. The curl installer records what it created in
`~/.local/share/tokenless/install-receipt`, which `scripts/uninstall.sh`
consumes to remove exactly those paths; its source-build path is CLI-only
(no adapters) and needs Git and `patch` to fetch the pinned RTK source. Agent frameworks can run the same steps through the
`install-tokenless` OS Skill. The full method matrix lives in
`docs/user-guide/en/tokenless/index.md`.

`~/.local/share/anolisa/adapters/tokenless` is shared with anolisa-managed
installs, so neither public route takes it over blindly. Ownership has to be
proven: the npm postinstall only refreshes a tree carrying the marker it or the
curl installer wrote, and keeps anything else — a managed component install, a
tree from an older release, a manual copy — reporting where the resources inside
the package are. `ANOLISA_TOKENLESS_FORCE_ADAPTERS=1` overrides that. The curl installer restores a tree another owner placed there, records no
adapter directory for it, and proves ownership of everything it does record with
a per-install marker (`.tokenless-owner`) rather than a content hash alone — a
later anolisa or npm
install of the same version reproduces the same bytes, and its files, adapter
resources, framework registrations and npm package are left alone. A replacement
that fails halfway (a missing tag, a build error) puts the previous install back
instead of leaving the machine without a CLI.

Published npm packages cover Linux x86_64/aarch64, macOS Apple Silicon and
Intel Mac, and Windows x64. The `@anolisa/tokenless-darwin-x64` and
`@anolisa/tokenless-win32-x64` packages are available from 0.9.0. The standalone
installer uses npm on macOS and refuses a source-build fallback there: it
exits with an error instead of running `cargo`. On Windows, use npm directly.

ANOLISA-managed and adopted RPM installations place the available adapters
without changing an Agent product's user configuration. Run these commands
as the user who owns that configuration, and enable only the adapter you need:

```bash
anolisa adapter scan
anolisa adapter enable tokenless openclaw
anolisa adapter status tokenless
```

DeepSeek Harness requires at least one explicit profile name. When enabling
multiple profiles, pass every name in the same command; see the plugin section
below for the complete-set behavior. Use an enabled name when starting DSH:

```bash
anolisa adapter enable tokenless dsh --profile <profile>
dsh --profile <profile>
```

Developers building from source can use:

```bash
# Clone repo (no submodules needed)
git clone <repo-url>
cd Token-Less

# Full setup: build + install binaries + deploy all adapters
make setup
```

The source setup installs `tokenless` to `~/.local/bin` and deploys all
adapters for development. RTK is linked into `tokenless`; rewritten commands run
through `tokenless rtk`.

### Build the Python SDK

Framework authors can build the Python API from source:

```bash
make python-wheel
python3 -m venv /tmp/tokenless-python
/tmp/tokenless-python/bin/pip install target/wheels/anolisa_tokenless-*.whl
```

This target requires a discoverable CPython 3.11+ development environment and
uses `uvx` to provision Maturin by default. Install
[`uv`](https://docs.astral.sh/uv/) first, or run
`make python-wheel MATURIN=maturin` with a compatible Maturin already on
`PATH`. The same Python environment is required by `cargo test --workspace`;
plain workspace-default Cargo commands exclude the Python extension.

The `anolisa_tokenless` module supports CPython 3.11 and later on the platform
where its native wheel was built. It exposes the four Tokenless lifecycle
methods and bundles the matching `tokenless` executable, which runs rewritten
commands; TOON is linked into the native runtime. It does not require the
Tokenless CLI or system helper binaries. The
package is built and tested in this repository but is not yet published to
PyPI. See the [Python SDK guide](../../docs/developer-guide/en/sdk/tokenless/index.md) for
runnable lifecycle and Stats examples, the
[AgentScope SDK integration](../../docs/developer-guide/en/sdk/tokenless/agentscope.md) for
AgentScope attachment, the
[Agent integration guide](../../docs/user-guide/en/tokenless/framework-integration.md)
for product adapters, and the [runtime design](docs/design/runtime-library.md) for internal contracts.

The same wheel provides typed, read-only statistics queries without requiring
the CLI. Point `TokenlessStats` at the state directory used by the runtime, or
use the lazy `sdk.stats` client:

```python
from anolisa_tokenless import TokenlessStats

stats = TokenlessStats("/absolute/path/to/tokenless-data")
summary = stats.summary()
print(summary.total.tokens_saved, summary.total.tokens_saved_percent)
```

Token counts are estimates and only operations with positive savings are
recorded. `show()` and detailed `diff()` results may contain sensitive tool
input and output stored in `stats.db`. Read-only describes the API surface:
opening the client follows CLI initialization and may create or migrate
`stats.db`, so the data directory must be writable. `summary(limit=None)` and
`compare(..., limit=None)` inspect at most the newest 10,000 records. For a
session or tool-use diff, at most the newest 10,000 matching records are read.
For a meaningful comparison, pass a dry-run session first and an active
Tokenless session second.

## CLI Usage

The standalone `compress-schema` and `compress-response` commands use this
content-dependent savings check rather than a fixed byte or character minimum.
The description, string, array, and depth limits in the
[CLI reference](../../docs/user-guide/en/tokenless/cli-reference.md)
trigger individual transformations; they are not minimum total payload sizes.
Agent adapters may apply separate pre-check thresholds; see the
[Agent integration guide](../../docs/user-guide/en/tokenless/framework-integration.md#adapter-processing-rules).

### compress

Shared Agent hooks send lifecycle requests to `tokenless compress`; successful (or `exit_code`-opted failing) non-bypassed PostTool JSON, eligible build/test logs, and diffs enter the Runtime-owned Pipeline, while successful non-error inputs can also use CSV/TSV tables, HTML, browser snapshots, and mixed regions. Tool errors omitting `exit_code` and Level E1 hard/short errors bypass compression and keep their original output (`additional_context` environment-error attribution is retired and remains `None`), while longer failing results carrying `exit_code` enter fact-guarded Level E2 compression.

Under the default `post_tool_replacement: "full_retrievable"` capability, PreTool leaves recognized Cargo, pytest, npm/Jest, Go, and Make build/test commands as well as native preview/search invocations (`find`, `head`, `tail`, `grep`, `rg`) unchanged across direct and built-in-wrapper spellings (`env -C`/`-S`, `timeout`, `time`, `nice`, `nohup`, `uv run`, etc.) so their output has a single PostTool owner. Hosts declaring `lossless_only` restrict native preservation to preview/search calls, and `none` disables PreTool exemptions so RTK rewriting applies. Other supported commands may be rewritten by RTK. Successful results enter PostTool only when complete execution receipts confirm unchanged output and PostTool supplies the exact registered execution command, preserving the original command's file-origin guards.

Claude Code 2.1.121 or newer, Qoder CLI, OpenCode, Command Code, and Cosh-NG can
replace the live result. Their PostTool requests enable recovery when bare `tokenless`
also resolves on the shell `PATH`. A compression Marker then tells the model to
run the exact `tokenless retrieve` command through the existing shell tool. The
hook recognizes only a successful, standalone command
with a valid Hash or Marker and sends its output through the Retrieve bypass,
preventing a second compression pass. Legacy copilot-shell and other hosts that
cannot replace the result remain lossless-only. BeforeModel Schema compression
still requires its separate authorized recovery capability. See the
[CLI reference](../../docs/user-guide/en/tokenless/cli-reference.md#compress)
for the request/response contract and an executable example.

When an accepted `before_model` compression reuses an existing schema recovery
payload, its statistics still record the emitted artifact and classify it as
`retrievable`. Refreshing a payload does not make truncation lossless or transfer
rollback ownership. Rejected candidates do not acquire emitted-artifact records;
existing payloads remain available to earlier callers. Historical statistics are
not rewritten by this correction.

### compress-schema

Compress a single tool schema:

```bash
# From file
tokenless compress-schema -f tool.json

# From stdin
cat tool.json | tokenless compress-schema
```

Compress a batch of tools (JSON array):

```bash
tokenless compress-schema -f tools.json --batch
```

A top-level request object with a `tools` array is also accepted without
`--batch`; OpenAI wrappers, Gemini `functionDeclarations` tool objects, and
bare Function Calling declarations are compressed while non-function tools and
fields outside `tools` are preserved:

```bash
tokenless compress-schema -f request.json
```

### compress-response

Compress an API response:

```bash
# From file
tokenless compress-response -f response.json

# From stdin
curl -s https://api.example.com/data | tokenless compress-response
```

Long arrays are truncated to a head+tail window: the first
`--truncate-arrays-at` items (default 32) plus the last
`--array-tail-preserve` items (default 8), with a truncation marker in
between; pass `--array-tail-preserve 0` for head-only truncation. By default
`compress-response` stashes the dropped middle segment so it can be retrieved
later (see [Reversible compression](docs/stash-reversible-compression.md)).
Pass `--no-stash` for lossy truncation, or `--stash-db <path>` to override the
stash database (default `~/.tokenless/stash.db`).

### retrieve

Recover a payload stashed during `compress-response`. Accepts a bare 24-hex
hash or any text containing a `<<tokenless:HASH>>` marker:

```bash
# Bare hash
tokenless retrieve c30ccf5ed1125e0ed871ba8e

# Historical markers remain accepted
tokenless retrieve '<<tokenless:c30ccf5ed1125e0ed871ba8e>>'
```

### compress-toon / decompress-toon

Encode JSON to TOON format (or decode back to JSON). Payloads shorter than
500 characters pass through unchanged by default (the same minimum the
adapter hooks apply); use `--min-toon-chars 0` to encode them anyway. A
payload holding a number TOON cannot carry exactly — `1e-400`, `-0.0`,
`1e3`, or a decimal longer than an `f64` — passes through unchanged too,
which is the same guard the automatic PostTool path applies:

```bash
# Encode JSON to TOON (short payload, gate disabled for this call)
echo '{"name":"Alice","age":30}' | tokenless compress-toon --min-toon-chars 0
# name: Alice
# age: 30

# Decode TOON back to JSON
echo 'name: Alice\nage: 30' | tokenless decompress-toon
# {"name":"Alice","age":30}
```

### Inspect token savings

`tokenless stats serve --data-dir /var/lib/tokenless --credential-file /run/secrets/tokenless-query`
runs an independent read-only HTTP service with Bearer validation, listening on
`127.0.0.1:7397` by default. The paths are deployment placeholders; the database
must already exist. See the [CLI reference](../../docs/user-guide/en/tokenless/cli-reference.md#read-only-http-queries)
for endpoints, pagination, and content access.

Use `stats summary` for totals, `show` for the stored before/after payload, or
`diff` to explain the estimated token saving and highlight only changed lines:

```bash
tokenless stats summary
tokenless stats summary --limit 1000
tokenless stats summary --compare <baseline-session> <active-session>
tokenless stats show 42
tokenless stats diff 42
tokenless stats diff --session <session-id>
tokenless stats diff --session <session-id> --tool-use-id <tool-use-id>
tokenless stats diff 42 --json
```

Summary gross savings cover the newest selected records (10,000 by default),
excluding dry runs. If that window omits stored rows, retrieval costs and net
savings are omitted because whole-history costs cannot be assigned to the
window reliably. Text output explains the omission; JSON adds `summary_scope`
with `records_selected`, `records_total` and `complete`, counted before dry-run
exclusion. Complete windows retain retrieval and net totals. Counts, records
and costs are read from one SQLite snapshot; no stored data is migrated.


`stats summary --limit` must be a positive integer; `--limit 0` is rejected at
parse time. `--compare` fails if either session has no records instead of
reporting 0% savings. Session overviews contain metrics only. Record and
tool-use reports include a unified content diff; consecutive active stages are
linked only when their stored output/input content matches exactly, avoiding
duplicate intermediate token counts. See
[Measuring Tokenless Savings](../../docs/user-guide/en/tokenless/measuring-savings.md)
for options and measurement limits.

### Trace correlation

Exported SLS records carry the trace identity of the host span they were
produced under, so an observability backend such as AgentLoop can attribute
token savings to a trace. Two optional environment variables supply it:

- `TOKENLESS_TRACEPARENT` — adapter-facing override, read first.
- `TRACEPARENT` — standard W3C variable, used when the override is absent,
  empty, or unparsable.

Injecting one is the launcher's responsibility: OpenTelemetry keeps the active
span in an in-process carrier and does not export it to child processes, so a
host or adapter that wants correlation must set one of them before spawning
Tokenless. Without a usable context the record shape is unchanged, and the
identity is written only to the SLS JSONL — never to the local `stats.db`. See
[Measuring Tokenless Savings](../../docs/user-guide/en/tokenless/measuring-savings.md)
and
[Configuration and Data Privacy](../../docs/user-guide/en/tokenless/configuration-and-privacy.md).

### Database location

Tokenless stores statistics and reversible-compression data in
`~/.tokenless/stats.db` and `~/.tokenless/stash.db`. Set one directory for both:

```bash
export TOKENLESS_DATA_DIR="$HOME/path/to/tokenless-data"
```

The directory may be any absolute path the current user can access, including
a managed service directory under `/var/lib`; filesystem root, relative paths,
and parent traversal are rejected. The existing `TOKENLESS_STATS_DB`,
`TOKENLESS_STASH_DB`, and `--stash-db` overrides take precedence but must stay
under the real user home or selected data directory. Configuration remains at
`~/.tokenless/config.json`.

## copilot-shell Hooks

The adapter provides hooks that are auto-discovered by copilot-shell via the cosh extension manifest:

| Hook | Event | File | Description |
|------|-------|------|-------------|
| Tool Ready (hard-disabled) | PreToolUse (all tools) | `tool_ready_hook.sh` | Silent pass-through; no check, repair, context, or block |
| Command rewriting | PreToolUse (Shell) | `rewrite_hook.py` | Rewrite commands via RTK |
| Response compression + attribution + TOON | PostToolUse | `compress_response_hook.py` | Compress + env error attribution + TOON |
| Schema compression | BeforeModel | `compress_schema_hook.py` | Passes through lossy transformations until the host exposes marker-authorized recovery |

### Install

```bash
make cosh-extension-install  # or: make openclaw-install, make hermes-install
```

Hooks are registered via the cosh extension manifest (`cosh-extension.json`) and auto-discovered by copilot-shell — no manual `settings.json` configuration needed.

## Tool Ready

Tool Ready was designed to prevent wasted LLM tokens from retrying commands that fail due to missing environment dependencies.

**Legacy behavior**: Before each tool call, the `tool_ready_hook.sh` hook checked the tool's dependency list (from `tool-ready-spec.json`). Missing dependencies could produce `NOT_READY` with "Skip retry" guidance.

Tool Ready is currently hard-disabled across all adapters. Its registered hooks return before reading the dependency specification, checking the environment, attempting repair, or emitting a block decision. No environment variable can re-enable the legacy behavior; doing so requires an intentional source change and a new release.

Post-tool failure attribution, response compression, command rewriting, TOON encoding, Stash, and statistics are independent and remain active.

### env-check CLI

```bash
# Report the disabled state for a specific tool
tokenless env-check --tool Shell

# Report the disabled state for all tools
tokenless env-check --all

# Report the disabled state for checklist mode
tokenless env-check --checklist

# Machine-readable disabled state; no tools/summary checklist is emitted
tokenless env-check --checklist --json

# Accepted for compatibility; does not inspect or repair the environment
tokenless env-check --tool Shell --fix
```

These commands currently report that Tool Ready is hard-disabled and do not inspect or modify the environment.
Every JSON mode returns exactly the same three-field schema:

```json
{"tool":"checklist","status":"UNKNOWN","enabled":false}
```

`tool` identifies the requested tool or the `all`/`checklist` scope. The dormant
legacy `tools` and `summary` checklist fields are never emitted while the hard
bypass is active.

### Configuration

The dormant legacy per-tool dependencies remain in `tool-ready-spec.json`
(shipped within the adapter bundle at `common/tool-ready-spec.json`). The hard
bypass does not read this file:

```json
{
  "Shell": {
    "required": [
      { "binary": "jq", "package": "jq", "manager": "apt" }
    ],
    "recommended": [
      { "binary": "uv", "package": "uv", "manager": "pip", "pip_name": "uv",
        "fallback": [
          { "method": "cargo", "binary": "uv", "package": "uv" }
        ]
      }
    ]
  }
}
```

String format `"jq"` is also supported (auto-converts to object).

## OpenClaw Plugin

The plugin translates OpenClaw tool hooks and live result middleware into Protocol v2 operations:

| Hook | Event | Action | Status |
|---|---|---|---|
| Tool Ready | `before_tool_call` | Registered silent pass-through; no check, repair, context, or block | ⛔ Hard-disabled |
| PreTool | `before_tool_call` | Sends `exec` arguments to Core and applies the returned RTK rewrite | ✅ Active |
| PostTool | `registerAgentToolResultMiddleware` | Replaces supported tool text before the same-turn model request | ✅ Active |
| Retrieve | `registerTool` / `llm_input` / `after_compaction` | Recovers visible markers through static `tokenless_retrieve`, isolated by conversation UUID; compaction revokes previous grants | ✅ Active |
| Schema | — | Prompt hooks cannot replace model tool schemas | — |

Core owns RTK execution, JSON detection, compaction, TOON selection, thresholds, and final
arbitration. PreTool explicitly reports `post_tool_replacement` (`full_retrievable`, `lossless_only`,
or `none`) so Core can coordinate native command handling and RTK exemption. The plugin carries Core's
per-call `output_optimization` from PreTool into the matching PostTool request and forwards integer
`exit_code` for `command_output` error-log compression. Core resumes processing only when complete execution receipts confirm unchanged
output and PostTool supplies the exact registered execution command, restoring the original command
for file-origin checks; changed or unconfirmed output bypasses
compression. RTK fallback accepts only lossless candidates. Other results can use the static
`tokenless_retrieve` tool for HTML, Diff, browser snapshots, log reduction, and JSON truncation. Keep this tool allowed
by the host's tool policy. Without the tool API or a conversation UUID, only lossless candidates apply.
Prompt submission refreshes the allowed marker set. Compaction revokes old grants until the next
prompt supplies retained history; newly compressed results remain immediately recoverable.
Session end clears authorization, and a new conversation
cannot reuse another conversation's authorization. Retrieved originals bypass compression.

The plugin declares `contracts.agentToolResultMiddleware: ["openclaw"]` and must be explicitly
enabled in OpenClaw. PostTool replaces a single text block while preserving the rest of the tool
result; media and multi-block results pass through. It does not register a separate transcript
compression hook, so persistence does not compress or count the same result again.

Compression operations use the single `tokenless compress` entry point and fail open if Tokenless is
missing or returns an invalid response. For PostTool, fail-open retains the result received
from the host, including any prior truncation. Legacy hosts such as 2026.8.2 cap text at
100,000 UTF-16 code units when middleware is registered. They remain supported with this
limit; builds containing upstream commit `2f620b970a04` are recommended. See the
[OpenClaw compatibility notes](../../docs/user-guide/en/tokenless/framework-integration.md#openclaw)
for host limits and how to disable PostTool.

### Configuration

The adapter requires OpenClaw `2026.6.6` or newer. The install script rejects older or
unrecognized versions before installation, and package metadata declares the same minimum.
If the runtime middleware API is missing or registration throws, PostTool is disabled with a
warning; PreTool can continue. There is no transcript-only fallback.

Options in `openclaw.plugin.json`:

| Option | Default | Description |
|---|---|---|
| `rtk_enabled` | `true` | Enable RTK command rewriting |
| `post_tool_enabled` | `true` | Enable Protocol v2 PostTool replacement of live tool results |
| `tool_ready_enabled` | `true` | Register the currently hard-disabled Tool Ready hook |
| `verbose` | `false` | Log lifecycle rewrites and applied PostTool results |

The previous response, TOON, skip-tool, and shell-tool configuration keys are removed; Core now
owns those decisions.

The separate optional `selective-claw` context engine persists the recall IDs of its latest
successfully assembled context window. Its `expand_turn` tool can recover complete turns with
matching archived roles and content after cache eviction or restart. The saved boundary keeps
later appends out of the published turn. Turns without a usable anchor are missing after
cache loss. Old window labels can silently resolve to different turns in
the latest window, including across concurrent runs in one session. See the
[context engine configuration and recall boundaries](../../docs/user-guide/en/tokenless/framework-integration.md#openclaw).

## Hermes Agent Plugin

The plugin registers hooks at three Hermes events while Core owns the lifecycle policy:

| Strategy | Event | Action | Status |
|---|---|---|---|
| Tool Ready | `pre_tool_call` | Registered silent pass-through; no check, repair, context, or block | ⛔ Hard-disabled |
| Command rewriting | `pre_tool_call` | Opt-in (`TOKENLESS_HERMES_PRETOOL_RTK=1`); sends the command to Core, then blocks and suggests the returned RTK form | Opt-in (default off) |
| PostTool optimization | `transform_tool_result` | Sends final model-bound terminal/error results (with `exit_code`) to Core and applies accepted output | ✅ Active |
| Session tracking | `on_session_start` | Propagates agent/session IDs for stats recording | ✅ Active |
| Schema compression | — | Hermes exposes no schema-transform seam | — |
| Marker recovery | `transform_tool_result` | Labels a successful standalone `tokenless retrieve` shell result for the Core bypass | ✅ Active |

**How command rewriting works in Hermes**: PreTool RTK rewriting is disabled by default so shell
calls do not incur an extra retry round trip. When `TOKENLESS_HERMES_PRETOOL_RTK=1` (or `true` /
`yes`) is set, to remain compatible with Hermes releases that only support blocking, the plugin asks
Core for a rewrite, blocks the original shell command, and tells the agent to retry with the
returned command. The retry adds one tool-call round-trip. The final hook recognizes Core's
attributed RTK wrapper from the command Hermes actually executed, so RTK output bypasses a second
compression pass without correlating two different tool-call IDs. On failing terminal results
without a host `error` envelope field, the plugin also forwards `exit_code`
so Core can compress large diagnostic output while preserving facts cleanly.

When compression omits recoverable data, the Marker tells Hermes to run
`tokenless retrieve` through its existing shell tool. The adapter checks the
actual executed command; a successful standalone retrieve is returned unchanged
and never compressed again. If the Tokenless operation is unavailable or fails,
the hook leaves the host value unchanged.

### Install

```bash
make hermes-install
```

Enable the plugin:

```bash
hermes plugins enable tokenless
```

Or add to `~/.hermes/config.yaml`:

```yaml
plugins:
  enabled:
    - tokenless
```

## Qoder CLI Plugin

The plugin registers hooks at three Qoder events, covering three strategies:

| Strategy | Event | Action | Status |
|---|---|---|---|
| Tool Ready | `PreToolUse` | Registered silent pass-through; no check, repair, context, or block | ⛔ Hard-disabled |
| Command rewriting | `PreToolUse` | Rewrites shell commands via RTK for token savings | ✅ Active |
| Response compression | `PostToolUse` | Compresses tool responses and encodes to TOON format | ✅ Active |

Each hook degrades gracefully — if the corresponding binary is not installed, that hook is silently skipped.

When a compressed result contains a Retrieve Marker, Qoder can execute its
command through the existing shell tool. The successful result bypasses response
compression so the recovered payload reaches the model unchanged.

### Install

```bash
make qoder-install
```

## QwenWork Plugin (Windows x64 Local Mode)

Windows x64 supports native `tokenless.exe`, npm launchers, and QwenWorkCN
PowerShell hooks. Windows ARM64 is unsupported. Install the published package
with `npm install -g anolisa-tokenless`. For source builds, follow the
[Windows build instructions](../../docs/developer-guide/en/tokenless/windows.md#build-and-test-on-windows).
Git Bash and WSL are not required.

The Python adapter registers the PowerShell `PostToolUse` hook. Bash and
PowerShell commands run with their original arguments. PostTool uses the shared
command-output policy and protects file content.
See [Windows installation and validation](../../docs/user-guide/en/tokenless/framework-integration.md#qwenwork-windows-x64-local-mode).

## QwenWork Plugin (macOS)

The `qwenwork` adapter targets QwenWorkCN (千问办公) native Bash and macOS workspace
Shell sessions. It registers `PostToolUse` for **all tools** and compresses
eligible full results through the shared policy. Metadata-only callbacks from
`mcp_list`, `mcp_get`, or `mcp_call` pass through without replacing their real
output, and full MCP responses can be compressed. Statistics use `qwenwork`.
Workspace Shell hooks use the system user's `~/.tokenless` directory or a valid
absolute `TOKENLESS_DATA_DIR` for databases. A recovery-only `PreToolUse` hook
routes standalone `tokenless retrieve <hash>` commands to the bundled CLI when
present. Retrieval opens the same Stash in read-only mode.

After `anolisa install tokenless`, quit QwenWorkCN and explicitly sideload the plugin:

```bash
anolisa --dry-run adapter enable tokenless qwenwork
anolisa adapter enable tokenless qwenwork
anolisa adapter status tokenless
```

Restart QwenWorkCN and open a new session; check activation in the application.
The CLI verifies managed files, while loading and activation remain `unknown`.
It does not change settings or enable a disabled plugin. Linux VM sessions remain
unsupported. Workspace Shell state follows the Tokenless data directory, and its
single MCP text block is handled as shell output. Uninstall previous
script-managed installations with their original script before enabling through
the CLI; CLI-managed copies use `anolisa adapter disable tokenless qwenwork`.
Installation, removal, and compatibility baselines are covered in
[QwenWork integration](../../docs/user-guide/en/tokenless/framework-integration.md#qwenwork-macos).

## Claude Code Plugin

The plugin registers hooks at two Claude Code events, covering four strategies:

| Strategy | Event | Action | Status |
|---|---|---|---|
| Tool Ready | `PreToolUse` | Registered silent pass-through; no check, repair, context, or block | ⛔ Hard-disabled |
| Command rewriting | `PreToolUse` (Bash) | Rewrites shell commands via RTK for token savings | ✅ Active |
| Response compression | `PostToolUse` | Compresses tool responses and encodes to TOON format | ✅ Active |
| TOON encoding | `PostToolUse` | Pipeline step after response compression — encodes JSON to TOON format | ✅ Active |

Claude Code v2 requires plugins to be sourced from a registered marketplace. We expose the adapter's `claude-code/` directory as a single-plugin marketplace (`anolisa-tokenless`), then install `tokenless@anolisa-tokenless` from it. The marketplace name is component-scoped so multiple ANOLISA components can each register their own without colliding.

On Claude Code 2.1.121 or newer, a compressed result can direct the model to
run `tokenless retrieve` through Bash. The successful command result bypasses
compression and restores the complete payload.

### Install

```bash
make claude-code-install
```

## Codex Plugin

The plugin registers hooks at four Codex events, covering four strategies:

| Strategy | Event | Action | Status |
|---|---|---|---|
| Session check | `SessionStart` | Verifies tokenless CLI is installed and functional (non-blocking) | ✅ Active |
| Tool Ready | `PreToolUse` | Registered silent pass-through; no check, repair, context, or block | ⛔ Hard-disabled |
| Command rewriting | `PreToolUse` | Rewrites shell commands via RTK for token savings | ✅ Active |
| Environment diagnostics | `PostToolUse` | Adds actionable context only for classified environment failures | ✅ Active |

> **Codex protocol constraint**: `PostToolUse` cannot replace or suppress the
> original tool output. Tokenless therefore does not append compressed content,
> which would make the model-visible payload larger. First-pass savings for
> supported shell commands come from RTK rewriting the command before execution.

### Install

```bash
make codex-install
```

## OpenCode Plugin

The V1 `tool.definition` hook lacks the session/model-call context needed for authorized static
Schema recovery, so the Common Hook preserves definitions. Response compression and command
rewriting remain available. Supporting OpenCode's V2 plugin API requires a separate migration.

The local plugin uses OpenCode's mutable tool hooks, so compressed output
replaces the original model-visible response instead of being appended to it.

| Strategy | Event | Action | Status |
|---|---|---|---|
| Tool Ready | `tool.execute.before` | Registered silent pass-through; no check, repair, context, or block | ⛔ Hard-disabled |
| Command rewriting | `tool.execute.before` (bash) | Rewrites shell commands via RTK | ✅ Active |
| Response + TOON compression | `tool.execute.after` | Replaces structured tool output with a smaller representation | ✅ Active |
| Schema compression | `tool.definition` | Preserves schemas without static recovery authorization | — |

Enable the installed plugin through ANOLISA, then restart OpenCode:

```bash
anolisa adapter enable tokenless opencode
```

The driver creates `plugins/tokenless.js` under `OPENCODE_CONFIG_DIR`,
`XDG_CONFIG_HOME/opencode`, or `~/.config/opencode`, in that order. It ignores
`TOKENLESS_OPENCODE_CONFIG_DIR`; use `OPENCODE_CONFIG_DIR` for a shared custom directory.
Enable adopts an existing link to the same source path without directory aliases;
`anolisa adapter disable tokenless opencode` removes that link. Restart OpenCode after either operation.

For standalone source installs, use:

```bash
make opencode-install
```

The bundled lifecycle scripts additionally honor `TOKENLESS_OPENCODE_CONFIG_DIR` as the
highest-priority override. Both methods refuse conflicting files or links. To return to standalone
management after ANOLISA disable, rerun `make opencode-install` or the bundled `scripts/install.sh`.
See [framework integration](../../docs/user-guide/en/tokenless/framework-integration.md#opencode)
for the complete lifecycle.

If a response contains a Retrieve Marker, OpenCode can run the embedded
`tokenless retrieve` command through its existing shell tool. The adapter sends
the successful recovery result through the Core bypass without recompressing it.

## Command Code Mod

Command Code (`cmd`) discovers user-scope mods as loose files under
`~/.commandcode/mods` and compiles them with jiti, so the adapter ships a single
self-contained TypeScript mod and registers it with a symlink. The mod name
Command Code derives from that file, `tokenless`, is what `cmd mods list` prints
and what `cmd mods disable tokenless` accepts.

The ModApi exposes two mutating tool hooks and no tool-schema seam, so schema
compression is unavailable; the standalone `tokenless compress-schema` command is
unchanged.

| Strategy | Hook | Action | Status |
|---|---|---|---|
| Tool Ready | `beforeToolCall` | Registered silent pass-through; no check, repair, context, or block | ⛔ Hard-disabled |
| Command rewriting | `beforeToolCall` (`shell_command`, `powershell`) | Rewrites shell commands via RTK, carrying every other input field over | ✅ Active |
| Response + TOON compression | `afterToolCall` | Replaces the model-visible text of the result, keeping non-text blocks in place; a result whose text blocks are separated by a non-text block is left untouched | ✅ Active |
| Schema compression | — | The ModApi has no tool-definition hook | ⛔ Unavailable |

No built-in ANOLISA driver ships for `cmd` yet, so `anolisa adapter scan` does not
list it and `anolisa adapter enable tokenless cmd` reports an unknown framework.
Register the mod with the bundled lifecycle script instead:

```bash
make cmd-install
```

The script resolves the mods directory from `TOKENLESS_CMD_MODS_DIR`, then
`COMMANDCODE_HOME`, and finally `~/.commandcode`; creates `mods/tokenless.ts` as a
link to the bundled mod; and refuses to replace a file or link it does not own.
`make cmd-uninstall` removes only that link. Without a `cmd` binary on `PATH` the
installer prints a hint and exits 0, so `make setup` still completes on hosts
without Command Code.

Both overrides are installer-side only: Command Code scans
`~/.commandcode/mods` plus the mod files listed in its own `mods.paths`
setting, and reads neither variable, so the installer and `detect.sh` warn when
the resolved directory is not `~/.commandcode/mods`. List the mod file itself
under `mods.paths` in `~/.commandcode/settings.json` — the setting takes files,
not the directories holding them, and a directory entry is rejected with
`configured mod path not found` — or load the mod for a single session with
`cmd --mod <mods-dir>/tokenless.ts`; quote a path that contains spaces so the
shell does not split it.

Mods load once per process, so start a new session or run `/reload` after
installing or removing the mod. See
[framework integration](../../docs/user-guide/en/tokenless/framework-integration.md#command-code-cmd)
for the complete lifecycle.

Every hook call fails open: a missing runner, a hook timeout, or an undecodable
reply leaves the tool call exactly as Command Code would have run it. If a
response contains a Retrieve Marker, Command Code can run the embedded
`tokenless retrieve` command through its shell tool, and the adapter sends that
recovery result through the Core bypass without recompressing it.

## QwenPaw Plugin

The QwenPaw adapter is a native QwenPaw plugin. Its `plugin.py` registers an
AgentScope middleware through `api.register_middleware` and a
`tokenless_retrieve` tool through `api.register_tool`, and calls the in-process
`anolisa_tokenless.TokenlessSdk` directly:

| Feature | Middleware hook | Behavior | Status |
|---|---|---|---|
| Schema compression | `on_model_call` | Compresses tool schemas and appends the retrieve tool | ✅ Active |
| Command rewriting | `on_acting` | Rewrites `execute_shell_command` input via RTK after QwenPaw's approval step | ✅ Active |
| Response + TOON compression | `on_acting` | Replaces text blocks of tool results as `api_response` by default (including built-ins, MCP tools, skills, and custom plugins); explicit file-reading, media-viewing, and recall built-ins pass through untouched | ✅ Active |
| Recovery | `tokenless_retrieve` tool | Restores omitted content from the hash in a visible recovery instruction | ✅ Active |

```bash
make qwenpaw-install
```

The bundled installer prepares the plugin in an isolated profile and publishes
it to `<working dir>/plugins/tokenless/` (`QWENPAW_WORKING_DIR`, else
`COPAW_WORKING_DIR`, else an existing `~/.copaw`, else `~/.qwenpaw`). New installs
carry a `.tokenless-owner` marker. Upgrades retain the old directory, including
user files, in a printed backup location. An unmarked or foreign directory with
different files is refused; after inspecting it, set
`ANOLISA_TOKENLESS_FORCE_ADAPTERS=1` to preserve it in a backup and install the
new bundle. Symlinks and regular files are always refused. An unmarked legacy
conflict also stops `make setup`. Start or restart QwenPaw to load the plugin.

**Upgrading from 0.9.10 or earlier.** If `make setup` reports
`ownership is unverified`, check that the printed directory belongs to your
previous Tokenless script installation. From `src/tokenless`, retry just the
QwenPaw step once with `ANOLISA_TOKENLESS_FORCE_ADAPTERS=1 make qwenpaw-install`.
Keep the printed backup path for any local files, then restart QwenPaw.

The separate `anolisa adapter enable tokenless qwenpaw` command checks its own
ownership receipt and backs up the previous directory on managed upgrades.
The script and the command use different ownership markers, so upgrade with
the same installer you used originally. The script's frozen QwenPaw
desktop compatibility has not been verified; dependencies installed in the
temporary profile may be removed with it. See the
[framework guide](../../docs/user-guide/en/tokenless/framework-integration.md#qwenpaw)
for details. Records are written under `<workspace>/.tokenless` by default; set
an absolute `TOKENLESS_DATA_DIR` in QwenPaw's environment to override it.

Before the bundle is handed over, the installer probes that pinned wheel URL and
stops with an explanatory error when the asset answers `404`. Set
`ANOLISA_SKIP_WHEEL_PREFLIGHT=1` to skip the probe on offline or mirrored
networks; `ANOLISA_TOKENLESS_PROBE_TIMEOUT` bounds each probe in seconds
(default 15). See
[troubleshooting](../../docs/user-guide/en/tokenless/troubleshooting.md#qwenpaw-install-reports-an-unavailable-sdk-wheel)
for the full reference.

## DeepSeek Harness Plugin

The native DSH bundle defaults PreTool RTK (`tools/pre-execute`) to off (`rtkEnabled: false`); set
`rtkEnabled: true` to opt into block-and-suggest RTK retry hints. When the same agent retries
the exact suggested command, DSH keeps the retry's call ID. The adapter sends Core the
original call ID so it can match RTK receipts and consider compressing unchanged output.
On `tools/post-execute`, it sends
replaceable single-text tool results — and replaceable non-`isError`, non-signaled, non-timed-out
structured command failures — to Tokenless PostTool Core with `exit_code`.
Core owns content detection, JSON compaction, error-log compression, TOON selection, and acceptance
(environment-error attribution is retired).
When a reduced response contains a Retrieve Marker, DSH can run the embedded
`tokenless retrieve` command through its existing shell tool. The adapter
classifies the successful standalone command from `exec.arguments.command` and
sends its output through the Core Retrieve bypass, so it remains unchanged.
Recoverable compression is enabled only when bare `tokenless` resolves on the
shell `PATH` to the same executable selected by `tokenlessBin` or
`TOKENLESS_BIN` for Core. An absolute plugin-only or different binary is not
sufficient because the Marker emits the bare command.
DSH removes inherited `TOKENLESS_*` variables from model shell commands, so the
adapter publishes the selected state directory and optional statistics/Stash
database overrides as managed DSH shell facts. Core uses the same paths. The
data directory defaults to `.tokenless` in the session workspace and contains
a self-ignoring `.gitignore`; set `TOKENLESS_DATA_DIR`, `TOKENLESS_STATS_DB`, or
`TOKENLESS_STASH_DB` before starting DSH to select other absolute paths that
DSH's shell sandbox can access.
Error guidance stays active when response compression is disabled.

Enable the bundle for every desired DSH profile in one command by repeating
`--profile`:

```bash
anolisa adapter enable tokenless dsh \
  --profile web \
  --profile headless
```

Each enable or re-enable treats the supplied profiles as the complete desired
set. It removes the bundle from profiles recorded by the prior receipt but
omitted from the new command, so always include every profile that should keep
Tokenless. Each name must match a profile passed to `dsh --profile <profile>`.
Configuration belongs in that profile's `cordis.patch.yml`; see the
[DeepSeek Harness integration reference](../../docs/user-guide/en/tokenless/framework-integration.md#deepseek-harness-native-processing)
for every option and default.

## AgentScope Framework Integration

AgentScope 1.0.11 through 1.0.x and AgentScope 2.0.x applications install two same-version Python
wheels explicitly.
The framework integration uses the `anolisa-tokenless` runtime directly and
does not start a CLI subprocess. Neither Python package is currently published
to a package index. Build and install both wheels from a source checkout:

```bash
make python-wheel agentscope-wheel
python -m pip install \
  target/wheels/anolisa_tokenless-*.whl \
  target/wheels/anolisa_tokenless_agentscope-*.whl
```

The public entry point and configuration are the same across both major
versions. AgentScope 1.x and 2.x expose different lifecycle hooks, so only the
final attachment step differs.

AgentScope 1.x uses a Tokenless Toolkit so tools registered before or after
Agent construction, including MCP tools, receive the same lifecycle handling.
Installation requires an explicit session identifier.

```python
from agentscope.agent import ReActAgent
from anolisa_tokenless import ContentOrigin
from tokenless_agentscope import TokenlessAgentScope, TokenlessConfig, ToolContract

integration = TokenlessAgentScope(
    TokenlessConfig(
        data_dir="/absolute/path/to/tenant-tokenless-data",
    ),
    tool_contracts={
        "application_tool": ToolContract(ContentOrigin.API_RESPONSE),
    },
)
toolkit = integration.create_toolkit()
toolkit.register_tool_function(application_tool)
agent = ReActAgent(..., toolkit=toolkit)
integration.install(agent, session_id="conversation-id")
```

AgentScope 2.x receives the retrieval Tool and middleware during construction;
this works from 2.0.0 and does not depend on mutable Toolkit APIs added in later
patch versions.

```python
from agentscope.agent import Agent
from agentscope.tool import Toolkit
from anolisa_tokenless import ContentOrigin
from tokenless_agentscope import TokenlessAgentScope, TokenlessConfig, ToolContract

integration = TokenlessAgentScope(
    TokenlessConfig(
        data_dir="/absolute/path/to/tenant-tokenless-data",
        # retrieve_tool_name="tenant_tokenless_retrieve",
    ),
    tool_contracts={
        "application_tool": ToolContract(ContentOrigin.API_RESPONSE),
    },
)
toolkit = Toolkit(tools=[*application_tools, *integration.tools])

agent = Agent(
    ...,
    toolkit=toolkit,
    middlewares=integration.middlewares,
)
```

AgentScope App is supported from 2.0.3. It derives an isolated Tokenless data
directory for every user/agent/session below the configured absolute base
directory:

```python
from agentscope.app import create_app

app = create_app(..., **integration.app_options())
```

`app_options()` supplies one Middleware factory. AgentScope publishes that
Middleware instance's static Retrieve Tool through `list_tools()` and persists
Marker authorization in `AgentState.middle_context`.

Set a unique `retrieve_tool_name` in `TokenlessConfig` if the application
already defines `tokenless_retrieve`; App assembly does not expose the other
tools to this factory for a preflight collision check.

AgentScope 2.0.0 through 2.0.2 support direct Agent construction only; their App
APIs do not provide both Middleware-owned Tool publication and persisted
Middleware state. The existing `TokenlessMiddleware` 2.x API remains available
for compatibility; new code should use `TokenlessAgentScope`.

AgentScope supplies explicit contracts for its known shell, file, and API tools.
Register every custom tool with `ToolContract`: select `COMMAND_OUTPUT`,
`FILE_CONTENT`, or `API_RESPONSE`, and set `command_field` only for commands
that may be rewritten by RTK. Unknown custom tools fail during registration or
at the model boundary rather than guessing from output text. Compression
thresholds, TOON selection, diagnostics, and retrieval authorization remain in
Rust Core.

The read-only retrieval Tool has a static declaration and remains in the model
tool list across calls, avoiding tool-list churn when Marker visibility changes.
It accepts only a hash from the exact Marker set retained for the current model
call. Pass a different absolute `data_dir`
to each user or tenant for direct Agents;
`TOKENLESS_DATA_DIR` is only a process-wide fallback when `data_dir` is omitted.
Retain the default one-hour stash TTL unless the application has a deliberate
lifecycle policy, and do not expect retrieval across nodes.

Both AgentScope adapters enable schema compression, RTK command rewriting,
response compression, TOON, retrieval, and per-call attribution. The native wheel links TOON directly and runs rewritten
commands through its bundled `tokenless` executable; it does not search for
system executables. Host objects and streaming chunks
remain unchanged; only copied call arguments and final model-visible text are
transformed. Tool Ready remains hard-disabled.


## Build

For installed-package checks and optional real Agent tasks, see the
[release regression suite](tests/release_regression/README.md). It reports
tool-output savings and retrieval overhead separately.

To replay the OpenClaw plugin loader and compaction contract, first run
`make test-adapters` to build the debug CLI and plugin. With Node.js 24.15.0, install
the host in a temporary directory and run the explicit contract target:

```bash
openclaw_test_root="$(mktemp -d)"
npm install --prefix "$openclaw_test_root" --ignore-scripts --no-audit --no-fund openclaw@2026.6.6
make test-openclaw-host-contract OPENCLAW_TEST_DIST="$openclaw_test_root/node_modules/openclaw/dist"
```

Both the minimum supported version, 2026.6.6, and 2026.8.2 pass this replay;
repeat with `openclaw@2026.8.2` to check that version. The minimum host already
emits `after_compaction` during automatic compaction. The target requires
`OPENCLAW_TEST_DIST` and fails if it is absent, rather than skipping the host
test. It checks manifest tool registration, immediate compaction revocation,
new-result recovery and all three Core recovery reference formats, including
historical `<<tokenless:HASH>>` markers. It uses local Core and host callbacks
without calling a model.

To check OpenClaw's live delivery boundary with a locally scripted model, build the
CLI and plugin, then run the command matching your local Docker image:

```bash
python3 tests/test-openclaw-gateway.py --image tokenless-test-agent-openclaw:2026.8.2 --host-output-policy legacy
python3 tests/test-openclaw-gateway.py --image tokenless-openclaw-full:2f620b970a04 --host-output-policy normalized
```

The image must provide the corresponding OpenClaw build and Python 3.11+. Use
`legacy` for the documented 2026.8.2 image, or `normalized` for a build whose source
includes upstream fix `2f620b970a04`; select from source provenance, not the version
string alone. The test checks passthrough, immediate replacement, persistence,
single-count statistics, and Core failure recovery. It prints the evidence directory
and makes no cloud requests.

| Target | Description |
|---|---|
| `make build` | Build `tokenless` and OpenClaw/DSH plugins (release mode) |
| `make build-tokenless` | Build `tokenless` (via justfile) |
| `make python-wheel` | Build the native `anolisa-tokenless` wheel |
| `make agentscope-wheel` | Build the pure-Python AgentScope integration wheel |
| `make test-python-runtime` | Install and test the wheel in an isolated environment |
| `make test-agentscope-integration` | Test both wheels with supported AgentScope versions |
| `make install` | Copy all prebuilt files using `PREFIX`, `AWPRJ` and optional `DESTDIR`; no build or activation |
| `make install-legacy` | Retain the auto-building legacy user/system installation profile |
| `make test` | Run all tests (Rust + hooks) |
| `make test-hooks` | Run hook integration tests against the installed `tokenless` binary, whose version must match this checkout (`TOKENLESS_ALLOW_VERSION_SKEW=1` overrides) |
| `make lint` | Run clippy checks |
| `make fmt` | Format code |
| `make clean` | Clean build artifacts |
| `make package-raw` | Package prebuilt target binaries as an ANOLISA raw archive |
| `make adapter-install` | Install all available framework adapters |
| `make adapter-uninstall` | Remove all adapters |
| `make cosh-extension-install` | Install Copilot Shell extension |
| `make cosh-extension-uninstall` | Remove Copilot Shell extension |
| `make openclaw-install` | Install OpenClaw plugin |
| `make openclaw-uninstall` | Remove OpenClaw plugin |
| `make hermes-install` | Install Hermes Agent plugin |
| `make hermes-uninstall` | Remove Hermes Agent plugin |
| `make qoder-install` | Install Qoder CLI plugin |
| `make qoder-uninstall` | Remove Qoder CLI plugin |
| `make claude-code-install` | Install Claude Code plugin |
| `make claude-code-uninstall` | Remove Claude Code plugin |
| `make codex-install` | Install Codex plugin |
| `make codex-uninstall` | Remove Codex plugin |
| `make opencode-install` | Install OpenCode local plugin |
| `make opencode-uninstall` | Remove OpenCode local plugin |
| `make cmd-install` | Install the Command Code mod |
| `make cmd-uninstall` | Remove the Command Code mod |
| `make qwenpaw-install` | Install QwenPaw plugin via the qwenpaw CLI |
| `make qwenpaw-uninstall` | Remove QwenPaw plugin |
| `make setup` | Build, install, and register all adapters |

Override install paths:

```bash
make install PREFIX=/usr/local
```

## Raw Packaging

Raw packaging accepts an already-built `tokenless` executable
in one directory and applies the stable component payload layout:

```bash
make package-raw \
  BIN_DIR="$PWD/target/release-bins" \
  TARGET_OS=linux \
  TARGET_ARCH=aarch64 \
  OUTPUT_DIR="$PWD/dist"
```

Supported raw targets are `linux-x86_64`, `linux-aarch64`, `macos-aarch64`, and
`macos-x86_64`. `darwin`/`arm64` and `amd64`/`x64` are accepted as input
aliases, while artifact names always use the canonical ANOLISA labels. The
packer verifies the ELF or Mach-O architecture without executing cross-target
binaries, embeds the component-owned `.anolisa/component.toml`, materializes
adapter hook symlinks, and emits a reproducible
`tokenless-<version>-<os>-<arch>.tar.gz` archive. Set `SOURCE_DATE_EPOCH` when
the caller needs an epoch other than the source commit time.

Release and preview builds cross-compile both macOS architectures on Linux,
targeting macOS 11.0 or later. Intel Mac builds use the prepared
`darwin11-x86_64` profile and also produce a
`cp311-abi3-macosx_11_0_x86_64` Python wheel with RTK bundled. This build
support does not add Intel artifacts to previously published versions.
Previews of historical source tags retain the target matrix from that source;
tags predating the shared matrix keep the original three targets.

npm packaging also accepts prebuilt `linux-x64`, `linux-arm64`, `darwin-x64`,
and `darwin-arm64` binary directories under `target/npm-prebuilt`. The packer
validates and assembles them:

```bash
node packaging/npm/package-npm.js --all
```

See [npm/README.md](npm/README.md#packaging-for-npm) for the fixed directory
layout and single-target interface.

## Project Structure

| Path | Description |
|---|---|
| `crates/tokenless-cli/` | CLI binary — `tokenless` command (compress, stats, env-check) |
| `crates/tokenless-schema/` | BeforeModel tool-schema compression — `SchemaCompressor` |
| `crates/tokenless-compressors/` | Content-domain engines — `JsonCompressor`, `TabularCompressor` and `BuildLogCompressor` are connected to PostTool |
| `crates/tokenless-runtime/` | Lifecycle API and Runtime-owned `PostToolPipeline`, shared by CLI and language bindings |
| `crates/tokenless-protocol/` | Versioned adapter contract and shared `heuristic-v1` token estimator |
| `python/tokenless/` | PyO3 package exposing `anolisa_tokenless` for CPython 3.11+ |
| `python/agentscope/` | Independent AgentScope framework integration and wheel metadata |
| `adapters/tokenless/` | FHS adapter bundle — manifest, env-check spec/fix, hooks, OpenClaw plugin |
| `adapters/tokenless/hermes/` | Hermes Agent adapter — plugin + detect/install/uninstall scripts |
| `adapters/tokenless/qoder/` | Qoder CLI adapter — plugin + detect/install/uninstall scripts |
| `adapters/tokenless/claude-code/` | Claude Code adapter — marketplace + plugin + hooks dispatcher |
| `adapters/tokenless/codex/` | Codex adapter — plugin + Python hook scripts |
| `adapters/tokenless/opencode/` | OpenCode adapter — local JavaScript plugin + lifecycle scripts |
| `adapters/tokenless/cmd/` | Command Code adapter — jiti-loaded TypeScript mod + lifecycle scripts |
| `adapters/tokenless/qwenpaw/` | QwenPaw adapter — plugin manifest, AgentScope middleware, wheel requirements + lifecycle scripts |
| `third_party/rtk/` | RTK vendored source — command rewriting engine (justfile clone+patch) |
| `third_party/patches/` | Patches for vendored third_party sources |
| `packaging/raw/` | Component-owned ANOLISA raw packer and target validation |
| `Makefile` | Unified build system for the entire workspace |

## Prerequisites

- **Rust** toolchain >= 1.91 — the workspace MSRV, which RTK also requires. Install via [rustup](https://rustup.rs)
- **just** — build runner for rtk setup (clone + patch orchestration)
- **Git** — for rtk source download via justfile
- **CPython 3.11+ development environment and uv** — only for the Python wheel
  and commands that explicitly include all workspace members

## License

Apache License 2.0 — see [LICENSE](LICENSE).
