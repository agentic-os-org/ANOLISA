# ws-checkpoint

[中文版](README_zh.md)

Btrfs-based workspace snapshot system for AI Agents. ws-checkpoint is a runtime component of [ANOLISA](../../README.md) that provides filesystem-level checkpoint and rollback; latency depends on the filesystem, workload, and host environment.

## Features

- **Copy-on-write snapshots** — uses btrfs COW for efficient checkpoint and rollback; latency depends on the filesystem and workload
- **Daemon architecture** — privileged operations run in a daemon; CLI clients need no root
- **Unix Socket IPC** — bincode binary protocol for high-performance communication
- **systemd integration** — RPM one-click deploy, auto-start on boot
- **Snapshot listing** — table/json output formats
- **Diff between snapshots** — view file changes between any two checkpoints
- **Runtime status monitoring** — daemon and workspace health at a glance
- **Auto-cleanup** — daemon-side scheduled cleanup by count or age retention
- **TOML config hot-reload** — `ws-ckpt reload` reloads global `config.toml` and workspace `policy.toml`; backend and image settings require a daemon restart
- **Capacity alerting** — warns when any workspace exceeds 1000 snapshots or 90% filesystem usage

Setting the health check interval to zero disables periodic diagnostics; the
daemon still refreshes its advisory cache. See [CLI configuration](../../docs/user-guide/en/ws-ckpt/configuration.md#cli-based-configuration).

After a successful rollback through the OpenClaw or Hermes plugin, the next
turn-end checkpoint is skipped only for the restored workspace, whether the
rollback uses its ID or registered path. Other
workspaces keep their automatic checkpoints; preview and failed rollbacks do
not suppress them. Both plugins keep this state within the originating session,
so another session finishing first cannot consume it.

## Project Structure

```
ws-ckpt/
├── src/                       # Rust Cargo workspace
│   ├── Cargo.toml
│   ├── config.toml.sample     # Default config (shipped as /etc/ws-ckpt/config.toml, %config(noreplace), plus .sample reference)
│   ├── crates/
│   │   ├── common/            # Shared types, IPC protocol codec
│   │   ├── daemon/            # Daemon core logic
│   │   └── cli/               # CLI client
│   └── skills/                # OS Skills
├── docs/                      # Documentation
├── packaging/                 # RPM/raw specs, service resources and delivery rules
├── build-rpm.sh               # Compatibility wrapper for packaging/rpm/build.sh
└── .gitignore
```

## Quick Start

### Requirements

- Linux (Alinux 4 recommended)
- btrfs filesystem
- Rust 1.91+

The workspace root must not be an active mount point. Initialization moves the
original directory aside as a backup, and `rename(2)` fails with `EBUSY` on a
directory that is itself a mount point — most often an in-place SkillFS mount.
Unmount it (`skillfs stop <PATH>`, or `fusermount3 -u <PATH>`) before `init` or
the first `checkpoint`.

### Build

```bash
make build
```

[Maintainer guide: Raw packaging and GitHub builds](../../contribute/en/ws-ckpt/packaging.md)

### Install (RPM)

```bash
# Build RPM
./build-rpm.sh

# Install
sudo yum install /absolute/path/to/matching-rpms/*.rpm

# Start service
sudo systemctl start ws-ckpt
```

RPM outputs are under the component's `rpmbuild/RPMS/<arch>/`, not
`~/rpmbuild/`. Replace the install path above with a directory containing only
this build's matching version/release RPM set.

### Basic Usage

```bash
# Initialize a workspace
ws-ckpt init --workspace ~/my-workspace

# Create a checkpoint
ws-ckpt checkpoint --workspace ~/my-workspace -s initial -m "initial version"

# Create another checkpoint after changes
ws-ckpt checkpoint --workspace ~/my-workspace -s feature -m "add feature"

# Preview rollback
ws-ckpt rollback --workspace ~/my-workspace -s initial --preview

# Rollback to a snapshot
ws-ckpt rollback --workspace ~/my-workspace -s initial

# Delete a snapshot
ws-ckpt delete --workspace ~/my-workspace -s feature

# Fork a snapshot into an independent workspace
# (the parent directory must exist and the destination must be absent)
ws-ckpt fork --workspace ~/my-workspace -s initial --destination ~/my-workspace-variant

# Show the fork provenance tree
ws-ckpt tree --workspace ~/my-workspace-variant
```

`init` accepts directory paths only; relative paths are resolved from the
caller's working directory. A bare `ws-*` name is a path, not a registry ID.
An already registered path returns `AlreadyInitialized` without being migrated
again.

A forked workspace has its own writable subvolume and a pinned `fork-initial`
checkpoint, so later writes in the source and the fork stay independent. The
source is recorded in `fork-origin.json` beside the fork's snapshot index;
`tree --all` shows the whole provenance tree. See the
[user guide](../../docs/user-guide/en/ws-ckpt/cli-reference.md#creating-an-independent-workspace-from-a-snapshot).

### Snapshot Management

The Hermes `ws-ckpt-list` tool also accepts `{"limit":20}` for one page and
`{"limit":20,"cursor":"<next_cursor>"}` to continue. Add `"reverse":true` to list
newest snapshots first, and repeat it on every continuation request. Stop only at
`next_cursor:null`; `{}` still returns the complete table. See the [user guide](../../docs/user-guide/en/ws-ckpt/framework-integration.md#hermes-snapshot-list-pagination).

```bash
# List all snapshots
ws-ckpt list --workspace ~/my-workspace

# JSON output
ws-ckpt list --workspace ~/my-workspace --format json

# Read one explicit page (oldest first); output includes next_cursor
ws-ckpt list --workspace ~/my-workspace --limit 1000 --format json

# Continue that explicit page
ws-ckpt list --workspace ~/my-workspace --limit 1000 --cursor '<next_cursor>' --format json

# Diff between two snapshots
ws-ckpt diff --workspace ~/my-workspace --from msg1-step1 --to msg1-step2

# Diff snapshot vs current working tree (omit --to)
ws-ckpt diff --workspace ~/my-workspace --from msg1-step1

# Machine-readable file changes (no line-by-line content diff)
ws-ckpt diff --workspace ~/my-workspace --from msg1-step1 --format json

# Cleanup old snapshots, keep latest 5
ws-ckpt cleanup --workspace ~/my-workspace --keep 5
```

After interrupted cleanup, restart reconciles missing ordinary snapshots and
pins recovered orphans until explicitly deleted. Query them with
`ws-ckpt list -w <workspace> --orphans --format json`, then delete selected full
IDs with `ws-ckpt delete -w <workspace> -s <complete-id> --force`. Delete no longer
accepts prefixes. Missing pinned snapshots and guarded evidence remain unavailable;
deleting an absent target returns `SnapshotNotFound`. Upgrade CLI and daemon together.
See [snapshot recovery](../../docs/user-guide/en/ws-ckpt/troubleshooting.md#snapshot-recovery-after-an-interrupted-cleanup).

### Recovering interrupted initialization

Recovery confirmation uses the daemon-resolved workspace and snapshot count.
If the recovery target or snapshot set changes before execution, confirm again.
Update the CLI and daemon together to use this confirmation protocol.

`ws-ckpt recover -w <workspace> --force` also handles an unregistered workspace:
it restores `.pre-init-bak` and retains migrated subvolumes for inspection.
Successful registered recovery archives leftover backups without blocking the
next `init`. If a
registered workspace's live subvolume was deleted externally, use
`ws-ckpt unregister -w <workspace> --force` to remove its stale registration;
this restores no data and preserves snapshots and backups. For both commands,
`--force` only skips interactive confirmation. See the
[recovery guide](../../docs/user-guide/en/ws-ckpt/troubleshooting.md#recovering-interrupted-initialization-and-stale-registrations).

### Configuration

Configuration has two layers: **global** (`/etc/ws-ckpt/config.toml`, daemon-wide defaults) and **local** (`/var/lib/ws-ckpt/indexes/<ws_id>/policy.toml`, per-workspace override). The `ws-ckpt config` subcommand scope:

- No scope flag: prints read-only overview (global config + workspace override stats)
- `-g` / `--global`: view or modify the global config file
- `-w <workspace>` / `--workspace <workspace>`: view or modify a workspace's `policy.toml`

`backend.btrfs-loop.img_size` / `config -g --img-size` accepts integers of at
least **5 GiB** (default: 30 GiB); changes require a daemon restart. Invalid
configurations stop daemon startup rather than replacing other settings with
defaults. CLI updates validate before saving and can repair an existing
out-of-range value.

```bash
# View system status
ws-ckpt status --workspace ~/my-workspace

# View global config
ws-ckpt config -g

# Enable periodic auto-cleanup (global)
ws-ckpt config -g --enable-auto-cleanup

# Global retention policy (by count or age)
ws-ckpt config -g --auto-cleanup-keep 10
ws-ckpt config -g --auto-cleanup-keep 30d

# Per-workspace override (only auto_cleanup / auto_cleanup_keep)
ws-ckpt config -w ~/my-workspace                       # 3-column view: effective / local / global
ws-ckpt config -w ~/my-workspace --auto-cleanup-keep 5
ws-ckpt config -w ~/my-workspace --disable-auto-cleanup
ws-ckpt config -w ~/my-workspace --reset               # Remove local policy.toml, inherit global

# Hot-reload after manual config edits
ws-ckpt reload
```

`config -g` writes the global file, then verifies the daemon reloaded the same settings — it exits non-zero and lists any field that differs. In a Kubernetes sidecar deployment the CLI and daemon run in separate containers, so `/etc/ws-ckpt` must be on a volume shared by both, or global settings will not reach the daemon.

For BtrfsBase, set `[backend.btrfs-base] btrfs_mount = "/data"` to pin an
existing writable btrfs mount; data lives at `/data/ws-ckpt-data`. Restart to apply
backend settings. Without a pin, restarts reuse the persisted mount and fail if
it is unavailable. Changing the pin deliberately switches roots: previous
snapshots become invisible and startup can prune unpinned indexes. Switching
back does not recover them; leftover subvolumes reappear as pinned recovered
orphans. Back up state and data before changing it. `daemon --mount-path` applies only to BtrfsLoop.
See [storage selection](../../docs/user-guide/en/ws-ckpt/configuration.md#storage-backend-selection).

## Command Reference

| Command | Description |
|---------|-------------|
| `init` | Initialize a workspace |
| `checkpoint` | Create a snapshot checkpoint |
| `rollback` | Preview or rollback to a snapshot |
| `delete` | Delete a specific snapshot, not a workspace |
| `list` | List all snapshots in a workspace |
| `diff` | Show file changes between two snapshots |
| `cleanup` | Manually clean old snapshots |
| `status` | Show daemon and workspace status |
| `config` | View the overview, or modify global settings with `-g` and workspace retention with `-w` |
| `reload` | Notify daemon to reload `config.toml` |
| `recover` | Restore a plain directory or an interrupted initialization backup |
| `unregister` | Remove a missing-subvolume registration while preserving snapshots and backups |
| `plugin` | Install/uninstall ws-ckpt Agent runtime plugins (openclaw/hermes) |

Installing the ws-ckpt plugin requires OpenClaw >= 2026.4.24 for end-of-turn auto-checkpoints. The standalone installer stops if it cannot safely update the tool allowlist. Its uninstall path can still write configuration on OpenClaw >= 2026.2.13 when the required write capabilities are available.

Hermes plugin enable/disable calls have a timeout so an unresponsive runtime does not block local setup or cleanup indefinitely; see [Plugin Installation](../../docs/user-guide/en/ws-ckpt/framework-integration.md#plugin-installation) for recovery steps.

## Components

| Component | Status | Description |
|-----------|--------|-------------|
| Daemon | Mostly complete | Runs as root and performs the actual filesystem operations |
| CLI | Mostly complete | init / checkpoint / rollback / delete / list / diff / cleanup / status / config / plugin |
| plugin | Mostly complete | OpenClaw / Hermes plugins with automatic checkpoint/rollback |
| skills | Available | `src/skills/ws-ckpt/SKILL.md` uses the CLI and can be used by Agents supporting this format |

## OpenClaw Skill

ws-ckpt ships a companion skill definition at `src/skills/ws-ckpt/SKILL.md`.
It uses the CLI and is not limited to OpenClaw; the Hermes installer can also
install this skill when no plugin bundle is available.

To install it manually from source, copy the directory into the OpenClaw skill path:

```bash
cp -r src/skills/ws-ckpt <your-openclaw-skills-dir>/ws-ckpt
```

## Development

```bash
# Run tests
cd src
cargo test --workspace

# Lint
cargo clippy --workspace -- -D warnings
```

## Documentation

- [User guide](../../docs/user-guide/en/ws-ckpt/index.md)
- [RPM packaging](docs/RPM-PACKAGING.md)

## License

Licensed under the Apache License, Version 2.0; see [LICENSE](../../LICENSE).

ws-ckpt interacts with the Linux kernel btrfs filesystem (GPL-2.0) solely through the
public system call interface, and invokes `btrfs-progs` (GPL-2.0) exclusively as
independent executable processes. No source code, object code, or header files from any
GPL-licensed component are incorporated, statically linked, or dynamically linked into
ws-ckpt. Such interaction constitutes an independent and separate work within the meaning
of GPL-2.0 Section 2 ("mere aggregation") and imposes no copyleft obligation on ws-ckpt.
