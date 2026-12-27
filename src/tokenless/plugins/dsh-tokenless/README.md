# `@anolisa/dsh-tokenless`

[中文文档](./README_zh.md)

Self-contained [Tokenless](../../README.md) plugin bundle for DeepSeek Harness (DSH). Install and enable once to get automatic tool-output compression, opt-in embedded RTK command rewrite suggestions, sandbox-safe original output recovery, local SQLite statistics persistence, diagnostics, agent-scoped storage cleanup, and a native DSH Web UI dashboard — with no separate ANOLISA, Tokenless CLI, or RTK installation and no runtime downloads.

## Requirements

- DeepSeek Harness (DSH) `>=0.2.0 <0.4.0` (verified live against `@deepseek-ai/dsh@0.3.0-rc.4`)
- Node.js `>=22.0.0` for the plugin itself (uses built-in `node:sqlite` and `node:zlib`; zero external npm dependencies; note `@deepseek-ai/dsh@0.3.0-rc.4` declares `^24.22.3 || >=26.13.1`)
- `pnpm` available on `PATH` when installing/removing via `dsh plugin` (DSH delegates `dsh plugin` commands to `pnpm`)
- Supported bundled CLI platforms:
  - `darwin-arm64` (macOS Apple Silicon)
  - `darwin-x64` (macOS Intel)
  - `linux-arm64` (Linux aarch64, glibc)
  - `linux-x64` (Linux x86_64, glibc)
  - `win32-x64` (Windows x86_64)

## Installation

Install the built universal tarball directly into your DSH profile (works offline; never modifies global `PATH` or an existing global `tokenless` installation):

```bash
dsh plugin --profile web add ./anolisa-dsh-tokenless-0.9.9.tgz
```

For headless / TUI profiles (background compression without Web UI):

```bash
dsh plugin --profile headless add ./anolisa-dsh-tokenless-0.9.9.tgz
```

On first start, the plugin asynchronously extracts the matching platform CLI binary into `<DSH_HOME>/cache/anolisa-tokenless/bin/<version>-<platform>-<arch>/`, verifies SHA-256 digests and `--version`, and sets executable permissions. While preparation is running, tool calls pass through unchanged without blocking DSH. Subsequent restarts reuse the verified cached binary.

## Usage

- **Automatic compression**: Enabled by default once the bundled CLI is ready. Compresses eligible command outputs, tool responses, and structured command errors using the upstream DSH adapter (`src/tokenless/adapters/tokenless/dsh/dist/index.js`) and Tokenless Core. Compression keeps running when the dashboard panel is closed or in headless profiles.
- **Original output recovery**: Registers the static `tokenless_retrieve` host tool (Protocol v2 `RecoveryMethod::Tool`) and incrementally tracks model-visible markers across `agent/pre-step`. Retrieval executes in the host process against the bundled CLI and the session's active data directory, so it works without `tokenless` on `PATH`, inside read-only sandboxes, and across restarts/upgrades.
- **Statistics dashboard**: Open **Tokenless** from the DSH left sidebar (`sidebar.panellist` → `main` keyed slot). Includes `Today` / `7d` / `All` ranges, KPI overview, interactive stacked bar trend chart (click a bar to filter sessions), sortable/searchable/paginated session list, lazy-loaded inline call details, right-hand diff drawer with copy and segmented expansion, Markdown report export, read-only diagnostics modal, and 5 agent-scoped storage cleanup actions.
- **Owner-only UI RPC**: Dashboard queries and cleanup endpoints are served exclusively via DSH's exact Fetch route `/api/tokenless/rpc` (owner principal enforced by DSH) and are never registered as model-callable tools.

## Configuration

Configure options by updating the `anolisa-tokenless` entry via a DSH profile patch overlay (for example `dsh --profile web --patch ./tokenless.patch.yml`):

```yaml
- id: anolisa-tokenless
  config:
    rtkEnabled: true
```

All fields are optional:

| Option | Type | Default | Description |
| --- | --- | --- | --- |
| `responseCompressionEnabled` | `boolean` | `true` | Enable automatic PostTool output compression. |
| `rtkEnabled` | `boolean` | `false` | Enable opt-in PreTool RTK retry suggestions (`deny` + `[tokenless:rewrite] Re-execute as: ...`). |
| `agentId` | `string` | `"dsh"` | `agent_id` recorded in `stats.db` and used to scope dashboard queries and cleanup. |
| `recoveryMode` | `"auto" \| "tool" \| "shell" \| "none"` | `"auto"` | Recovery capability advertised to Tokenless Core (`auto` prefers `tokenless_retrieve`). |
| `timeoutMs` | `number` | `3000` | Per-invocation timeout (ms) for `tokenless compress`. |
| `maxBuffer` | `number` | `2097152` | Max stdout buffer (bytes) for `pre_tool` / `post_tool` (`retrieve` uses at least 16 MB). |
| `tokenlessBin` | `string` | bundled | Explicit CLI executable override (also respects `TOKENLESS_BIN`). Never scans `PATH`. |
| `dataDir` | `string` | `<session.cwd>/.tokenless` | Override Tokenless state directory (also respects `TOKENLESS_DATA_DIR`). |
| `statsDb` | `string` | `<dataDir>/stats.db` | Override `stats.db` path (also respects `TOKENLESS_STATS_DB`). |
| `stashDb` | `string` | `<dataDir>/stash.db` | Override `stash.db` path (also respects `TOKENLESS_STASH_DB`). |
| `includeDefaultHome` | `boolean` | `true` | Include `~/.tokenless/stats.db` (strictly filtered by `agentId`) during dashboard discovery. |

Tokenless Core settings in `~/.tokenless/config.json` (`compression_enabled`, `stats_enabled`) and environment overrides (`TOKENLESS_COMPRESSION_ENABLED`, `TOKENLESS_STATS_ENABLED`) remain authoritative and are surfaced in the dashboard and diagnostics modal.

## Data Storage & Multi-Workspace Discovery

- By default, each workspace stores state in `<workspace>/.tokenless/{stats.db,stash.db}` with a `.gitignore` containing `*`.
- The dashboard discovers databases from explicit overrides, DSH `workspaceRegistry`, DSH `sessionPersistence`, a plugin-owned registry of previously observed DSH data directories (`<DSH_HOME>/plugins/anolisa-tokenless/workspaces/`), the current working directory, and optionally `~/.tokenless/stats.db`.
- Discovered databases are never scanned across the whole disk, are deduplicated by canonical `(dev, ino)` / `realpath`, and are strictly filtered by `agent_id`.
- Storage cleanup runs per-database inside a transaction (`BEGIN IMMEDIATE`) and deletes/trims only rows matching `agent_id`. Other agents' rows, shared DB files, and `stash.db` are preserved.

## Upgrade, Disable, and Uninstall

- **Upgrade**: Re-install the newer `.tgz` with `dsh plugin --profile <name> add ./anolisa-dsh-tokenless-<new>.tgz`. The new CLI extracts into a separate `<new>-<target>` cache directory; older `<old>-<target>` directories are retained under `${DSH_HOME:-$HOME/.dsh}/cache/anolisa-tokenless/bin/` so concurrent profiles running another version stay intact, and can be removed manually once unused.
- **Disable / Re-enable**: Disable or enable the bundle through DSH Plugin Manager or `dsh plugin`. Lifecycle hooks, `tokenless_retrieve`, the RPC route, and client slots dispose cleanly; cached CLI and workspace stats are preserved.
- **Uninstall**: Remove the plugin with `dsh plugin --profile <name> remove @anolisa/dsh-tokenless`. Workspace `.tokenless/stats.db` and `stash.db` files are untouched. Optionally remove plugin cache/state:

```bash
rm -rf "${DSH_HOME:-$HOME/.dsh}/cache/anolisa-tokenless" \
       "${DSH_HOME:-$HOME/.dsh}/plugins/anolisa-tokenless"
```

## Architecture & Development

```text
src/tokenless/plugins/dsh-tokenless/
├── cordis.patch.yml          # DSH bundle patch inserting `anolisa-tokenless`
├── package.json              # DSH bundle + web client manifest (0 runtime deps)
├── scripts/
│   ├── build.mjs             # 10-step build, verify, bundle, test, and pack script
│   └── build.sh              # Shell entrypoint wrapper
├── src/
│   ├── host/
│   │   ├── index.js          # Cordis host entry (`inject = ['tools', 'shellEnv']`)
│   │   ├── binary-manager.js # Atomic gzip extraction, SHA-256 & version checks, cache/upgrade
│   │   ├── upstream-adapter.js # Dev re-export; replaced with upstream adapter at build time
│   │   ├── recovery.js       # `tokenless_retrieve` tool & `agent/pre-step` marker tracker
│   │   ├── stats-store.js    # Lazy `node:sqlite` discovery, chain-linking, diagnostics, cleanup
│   │   ├── rpc.js            # Owner-only `/api/tokenless/rpc` exact Fetch route
│   │   └── paths.js          # DSH home, overrides, file identity, Git HEAD, workspace registry
│   └── client/
│       ├── index.js          # Registers `tokenless` locale, `main`, and `sidebar.panellist`
│       ├── Dashboard.js      # Top bar, 5:7 KPI & trend row, session list, modals, export
│       ├── Chart.js          # Continuous stacked bar trend chart with click-to-filter
│       ├── SessionList.js    # Sort, search, pagination, lazy expand, empty/onboarding states
│       ├── DiffDrawer.js     # Slide-over diff drawer with copy & segmented expand
│       ├── DiagnosticsModal.js # Read-only live diagnostic checks modal
│       ├── StorageModal.js   # 5 agent-scoped cleanup actions with preview & confirm
│       ├── api.js            # `ctx.connection.rpc.call` wrapper
│       ├── format.js         # Formatters, Markdown export, diff summary
│       ├── icons.js          # Inline SVG icons
│       ├── locales.js        # `zh` and `en` dictionaries
│       └── styles.css        # Scoped CSS using DSH `--dsw-alias-*` semantic tokens
└── test/                     # `node --test` unit, integration, client, and `.tgz` smoke tests
```

### Building & Upgrading Tokenless Version

No `npm install` is required — only Node.js `>=22`, `tar`, and `python3` (or `unzip`).

```bash
# Auto-select latest stable tokenless/v* GitHub release and build universal .tgz
./scripts/build.sh --version latest

# Build for a specific Tokenless release
./scripts/build.sh --version 0.9.9

# Offline build reusing cached or pre-downloaded archives and a local ANOLISA checkout
./scripts/build.sh --version 0.9.9 --anolisa-dir /path/to/ANOLISA --prebuilt-dir /path/to/archives --offline

# Custom output/cache dirs or host-only local cargo build
./scripts/build.sh --version 0.9.9 --targets linux-x64 --build-local --output-dir /tmp/out --cache-dir /tmp/cache
```

Upgrading to a newer Tokenless release only requires re-running `./scripts/build.sh --version <new>` (or `--version latest`) and distributing the resulting `out/anolisa-dsh-tokenless-<new>.tgz` and `.sha256`. By default, `build.sh` uses the detected local ANOLISA checkout (so `--version latest` will not silently swap out the current branch's adapter); pass `--fetch-source --source-sha256 <sha256>` to explicitly download and verify a release tag source tarball. Set `GITHUB_TOKEN` (or `GH_TOKEN`) to avoid unauthenticated GitHub API rate limits with `--version latest`. Every cached or `--prebuilt-dir` release archive requires a matching `.sha256` checksum file. When `--build-local` is set, the host target is always compiled from `--anolisa-dir` (taking precedence over cached or prebuilt archives) after preparing and verifying `src/tokenless/third_party/rtk` via `src/tokenless/packaging/build/setup-rtk.sh` (when combined with `--offline`, run `setup-rtk.sh` beforehand and Cargo is invoked with `--offline`).

### Running Tests

```bash
# Plugin unit, integration, client bundle, and packaged .tgz smoke tests
TOKENLESS_BUILT_PACKAGE=./out/anolisa-dsh-tokenless-0.9.9.tgz node --test ./test/*.test.mjs

# Upstream lean DSH adapter compatibility tests (from repo root)
bash src/tokenless/tests/test-dsh-adapter.sh
```
