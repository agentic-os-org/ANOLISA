# anolisa

[中文版](README_zh.md)

Unified CLI gateway for ANOLISA — manages component lifecycle, framework adapters, and telemetry. anolisa is the primary user entry point of the [ANOLISA](../../README.md) project, providing a single command to install, update, diagnose, and orchestrate all components.

## Quick Start

```bash
# List available components
anolisa list

# Install a component
anolisa install agent-memory

# Check component health
anolisa status agent-memory

# Update everything
anolisa update all
```

## Command Overview

### Tier 1 — Component Lifecycle

| Command | Description |
|---------|-------------|
| `list` | List available components (alias: `ls`) |
| `install` | Install a component from a configured raw or RPM backend |
| `uninstall` | Uninstall a component |
| `update` | Update a component, CLI itself (`self`), or all |
| `upgrade` | Apply an RPM/system-image upgrade plan (system scope) |
| `status` | Show component health |
| `doctor` | Diagnose issues and suggest fixes |
| `logs` | Query component logs (`--severity`, alias `--level`) |
| `restart` | Restart a component service (`--dry-run` lists units without dispatching) |
| `repair` | Reconcile state after manual RPM changes |
| `adopt` | Record an existing system RPM as adopted without default removal authority |
| `forget` | Drop state record without package operations |

`status` and `doctor` allow content edits to raw-installed `type = "config"`
files while continuing to check their presence, permissions, and path safety.

`logs --since <RFC3339>` applies an inclusive timestamp filter, accounting for
offsets and fractional seconds. Records with unparseable timestamps are excluded
only when `--since` is set.

### Tier 2 — Management

| Command | Description |
|---------|-------------|
| `adapter` | Manage component-to-framework adapters (scan / enable / disable / status) |
| `register` | Join / leave Agentic OS Co-Build Program |
| `env` | Show environment detection results |
| `bug` | Generate a bug report (`--component cosh-ng` also summarizes the cosh-shell diagnostic bundle; `COSH_SHELL_BIN` overrides the binary) |
| `telemetry` | Manage telemetry collection and reporting |

By default, `anolisa adapter enable <component> openclaw` accepts the plugin's
declared capabilities when each host command supports capability consent.
Add `--no-accept-capabilities` to withhold automatic consent during both
installation and activation. This does not revoke existing host authorization
or authorize an unsafe-install bypass.

Enable the Tokenless local plugin with `anolisa adapter enable tokenless opencode`.
ANOLISA manages its plugin link; restart OpenCode after enabling or disabling it.
See the [adapter reference](../../docs/user-guide/en/getting-started/anolisa-cli.md#adapter)
for custom configuration directories and existing-installation ownership.

Enable Tokenless in QwenWorkCN native Bash and macOS workspace Shell sessions with
`anolisa adapter enable tokenless qwenwork`. Restart the desktop application and
check activation there; CLI status verifies files but reports activation as
`unknown`. Existing script installations must be uninstalled before CLI enable.

Cosh adapters select and enable their delivered user source through cosh's native
registry. Use a cosh-ng build supporting conditional adapter source cleanup;
restart existing cosh sessions after enable or disable. Status verifies catalog
configuration and reports resident-session loading as `unknown`.

## Install Modes

| Mode | Prefix | When |
|------|--------|------|
| `system` | `/usr/local` (or custom `--prefix`) | Running as root (default) |
| `user` | `~/.local` | Running as non-root (default) |

Override with `--install-mode user|system`.

Read-only discovery is broader than mutation scope: a user invocation can
list, inspect, diagnose, and attach adapters to a visible system installation.
Lifecycle mutations still target only the selected scope. Therefore
`anolisa --install-mode user install <component>` may create a separate user
installation even when the same component is already installed system-wide.

## Global Options

| Flag | Effect |
|------|--------|
| `--dry-run` | Print plan without executing |
| `--json` | Machine-readable JSON output |
| `-v, --verbose` | Increase verbosity |
| `-q, --quiet` | Suppress non-error output |
| `--no-color` | Disable colored output |

See the [full CLI guide](../../docs/user-guide/en/getting-started/anolisa-cli.md)
for command forms, scope behavior, and recovery workflows.

RPM installs support Yum 3 and DNF 4. Use `sudo` with RPM `--dry-run`
to check dependencies and conflicts before installing.

For raw installs, `anolisa install <component> --backend raw --no-deps`
skips runtime dependency checks and installation. It also works with `--all`;
ensure the required dependencies are available before use. Successful installs
print a reminder to stderr unless `--quiet` is set. RPM rejects this option.

## Architecture

Five-crate Cargo workspace:

| Crate | Responsibility |
|-------|---------------|
| `anolisa-cli` | Command parsing, dispatch, terminal UI |
| `anolisa-core` | Component resolution, lifecycle planning, adapter management |
| `anolisa-env` | Environment detection (distro, arch, capabilities) |
| `anolisa-build` | Build-time codegen and asset embedding |
| `anolisa-platform` | Filesystem layout, native package queries/transactions, systemd, privilege helpers |

Supports dual backends: **raw** (OSS tar.gz) and **RPM** (yum/dnf transactions).
The lifecycle planner separates ANOLISA-owned files from native-package
authority and records crash-recovery intent before side effects. Component
metadata is declared through `component.toml`.

ANOLISA ships the RPM integration contracts in `share/anolisa/components/`.
Component RPMs supply their runtime, plugins and skills independently; they do
not need to install ANOLISA metadata. RPM install/adopt saves the distribution
contract as a state snapshot for adapter management, while raw artifacts keep
their own release-specific contract. `bash scripts/package-manifests.sh /absolute/manifests.tar.gz`
assembles the data bundle consumed by `scripts/install-anolisa.sh`.
Prebuilt archives and native npm packages include the same registry beside
`bin/anolisa`; keep their `bin/` and `share/` trees together. Builds containing
`bin/anolisa-telemetry` also deliver that resident worker alongside the CLI.
It links only the telemetry core to reduce resident code pages; installs without
it retain the CLI upload loop. On upgrade, the RPM install/upgrade scriptlet
and `anolisa update self` re-run `telemetry enable`, which rewrites the unit
and restarts only a service this installation owns — one whose `ExecStart`
points at this install's CLI or worker; a host that opted out of collection is
never restarted. An upgrade that no longer ships the worker retires the old
binary and repoints the unit at the CLI fallback: a running service is
restarted through the rewritten unit, while a stopped one is rewritten with
a manager reload — never started, and its enablement state left unchanged,
so the next start cannot reference the
deleted binary and a deliberately disabled service stays disabled. The offline
`telemetry prepare --no-service` path writes and enables the unit for the
target system's first boot without reloading or starting anything in the
build environment. See the [telemetry command reference](../../docs/user-guide/en/getting-started/anolisa-cli.md#telemetry)
for the user-facing commands. A manually copied
single binary needs the installer data bundle for RPM adapter management.
The installer refuses to overwrite registry contracts still owned by older
component RPMs; upgrade those packages first.

The raw backend re-fetches the distribution index on every resolve and fails
when the repository is unreachable. Legacy `cache_ttl_secs` and
`offline_fallback` keys in `repo.toml` are still accepted for compatibility,
but the current raw backend ignores their values.

## Requirements

- Linux (x86_64 / aarch64) or macOS 11+ (arm64 / x86_64, limited)

Intel macOS prebuilt and npm support requires a release containing the
`darwin-x64` platform package. The website installer accepts both ARM and
Intel Macs running macOS 11 or later.
- Rust ≥ 1.93 (for source build)

## License

Apache License 2.0 — see [LICENSE](../../LICENSE).
