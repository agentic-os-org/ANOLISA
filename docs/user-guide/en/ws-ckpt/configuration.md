# Configuring ws-ckpt

[中文版](../../zh/ws-ckpt/configuration.md)

Use this page for daemon settings, storage selection, and workspace retention
policies. Plugin-specific settings are in [Agent integration](framework-integration.md).
Start with the [quick start](index.md) if you have not initialized a workspace.

## Configuration

### Daemon Configuration

The daemon configuration file is located at `/etc/ws-ckpt/config.toml`. This is a system-level configuration for the ws-ckpt daemon process.

`backend.btrfs-loop.img_size` is an integer measured in GiB (1 GiB = 1024³
bytes), with a minimum of **5** and a default of **30** when omitted. This is a
configuration policy, not a universal btrfs safety guarantee. Initial creation
is still subject to the percentage cap and available host space. Image-size
changes take effect at the next daemon restart, not on reload.

On restart, if loop-image size reconciliation fails while the existing image
remains verified as mounted (for example, before unmounting during a shrink or
during an in-place resize), the daemon logs a warning and continues startup
with the current image size. If a shrink fails after unmounting the image, or
if the mount is missing or its mount state cannot be verified after a
reconciliation failure, bootstrap aborts instead of continuing on an unmounted
directory or an exposed underlying mount. Retain the existing image file,
inspect the logs and fix the reported cause (see
[Service startup failures](troubleshooting.md#service-startup-failures)), and then restart the
service.

An invalid file stops daemon startup; unrelated settings are not replaced with
defaults. CLI updates validate the complete updated configuration before
saving, so an invalid update leaves the file unchanged. To repair a legacy
out-of-range value without discarding other settings, for example:

```bash
ws-ckpt config -g --img-size 30
```

TOML syntax or field-type errors still require manual correction. If the daemon
is offline, a valid correction is saved but the CLI may exit non-zero because
it cannot verify the daemon's configuration. Fix all invalid fields before
restarting; choose an image size that fits the workspace and retained history.

There is no user-side global config file. Plugin-specific auto-checkpoint behavior
is configured separately in [Agent integration](framework-integration.md).

### Storage backend selection

To use a particular native btrfs filesystem, edit `/etc/ws-ckpt/config.toml`:

```toml
[backend]
type = "btrfs-base"

[backend.btrfs-base]
btrfs_mount = "/data"
```

`btrfs_mount` is an absolute **mount point**, not a device or the data directory.
The mount must already exist, have an exact entry in `/proc/mounts`, use btrfs,
and be mounted read-write. The daemon checks the live filesystem and read-only
flags too. Data is stored in `/data/ws-ckpt-data`; do not set the option to that
child directory. A missing, unmounted, non-btrfs or read-only selection is an
error, even if another usable btrfs mount exists.

Backend type and location are selected separately:

- `[backend] type = "auto"` retains the backend type in
  `/var/lib/ws-ckpt/state.json`. An explicit `btrfs-base` or `btrfs-loop`
  overrides that type on restart.
- For BtrfsBase, an explicit `btrfs_mount` takes precedence over the mount
  derived from the persisted `data_root`. Detection is used only for a fresh
  backend selection without a BtrfsBase root to restore. A pin also selects
  BtrfsBase on a fresh `auto` install; it does not implicitly switch an existing
  BtrfsLoop installation while the type remains `auto`.
- Fresh detection chooses the first writable physical btrfs mount in kernel
  mount-table order, excluding loop devices. When several are available, the
  log lists all device/mount-point pairs and the choice, and recommends a pin.
  Detection uses one mount-table snapshot and the last exact entry for stacked mounts.
  Candidates that fail live validation are skipped in order; without any suitable
  candidate, a fresh `auto` install uses BtrfsLoop.

On restart, the recorded BtrfsBase mount must still be mounted at the same
path. Moving it elsewhere does not cause automatic discovery of its new
location. This policy identifies paths, not filesystem UUIDs or devices:
replacing the filesystem mounted at the same path is the operator's
responsibility. Legacy manifests that put the data directory in both path
fields remain supported through their `data_root`.

Changing a configured pin is an intentional root change and emits a warning;
it is not rejected as implicit drift. An explicit backend-type switch also
does not adopt data from the previous backend. In either case, previous
snapshots become invisible and startup reconciliation can prune unpinned
snapshot records from `/var/lib/ws-ckpt/indexes`. **Pointing back does not
recover pruned records**; their message, creation time and ancestry are lost.
Snapshot subvolumes still on the previous root reappear as pinned
[recovered orphans](troubleshooting.md#snapshot-recovery-after-an-interrupted-cleanup) that
auto-cleanup skips; review them with `ws-ckpt list --orphans` and delete them
explicitly. Stop the daemon and back up the manifest, indexes
and snapshot data before an intentional switch. This setting does not migrate
any data.

Upgrade the CLI and daemon from the same build together; the reload reply
contains the expanded backend configuration. Use `sudo systemctl restart ws-ckpt`
after upgrading or editing backend settings.
`ws-ckpt reload` warns about a changed mount pin and keeps the active root until
restart. `ws-ckpt daemon --mount-path` configures only BtrfsLoop; it does not
select a BtrfsBase filesystem. Malformed configuration or an unreadable
`state.json` stops startup instead of silently choosing a default backend.
Repair the configuration or restore the original mount/state before retrying;
removing the manifest starts a fresh selection and is not a recovery procedure.

### CLI-Based Configuration

Configuration has two layers: **global** (`/etc/ws-ckpt/config.toml`, daemon-wide defaults) and **local** (per-workspace `policy.toml` overrides). Running `ws-ckpt config` without a scope prints a read-only overview; `-g` views/edits the global config; `-w` can only override `auto_cleanup` and `auto_cleanup_keep` — the remaining fields (interval / image / health check) are daemon-wide and can only be set via `-g`; `-w <workspace> --reset` removes the workspace override and falls back to the global config.

After loading a valid global configuration, `ws-ckpt reload` attempts every workspace policy. If any policy cannot be loaded, the command lists each failure and exits non-zero after applying the valid global configuration and other workspace policies. Each failed workspace keeps its live in-memory policy; `ws-ckpt config -w <workspace>` warns that this retained view may differ from `policy.toml`. Repair the file and rerun `ws-ckpt reload`, or run `ws-ckpt config -w <workspace> --reset` to discard the override.

During an orderly shutdown, the daemon finishes any workspace policy update
or reset that has started writing to disk. If the client loses the reply,
check the workspace policy after restart before retrying.

Setting `ws-ckpt config -g --health-check-interval 0` disables periodic health
diagnostics. The daemon still refreshes the advisory cache at the default
300-second interval and after workspace or global configuration changes. CLI
warnings are best effort: they are omitted until a
complete sample is available and if the last successful sample is over 600
seconds old.

```bash
# Enable auto-cleanup, keep checkpoints for 7 days
ws-ckpt config -w /home/user/projects/my-project --enable-auto-cleanup --auto-cleanup-keep 7d

# Global config
ws-ckpt config -g --enable-auto-cleanup --auto-cleanup-keep 20
```

Count and age retention applies only to unpinned snapshots without guarded
checkpoint evidence. Auto-cleanup leaves checkpoints with retained guarded
evidence in place.

The global config file is read by the daemon, so `config -g` does more than write it: after saving `/etc/ws-ckpt/config.toml` it asks the daemon to reload, then compares what the daemon actually loaded against what was written. On any mismatch the command lists each differing field and exits non-zero instead of reporting success. If the connection drops before the reply arrives, the local file has been saved. The command exits non-zero because the daemon’s settings could not be verified.

This matters most in a Kubernetes sidecar deployment, where the CLI (app container) and the daemon run in separate containers with separate filesystems. Mount `/etc/ws-ckpt` on a volume shared by both containers (an `emptyDir` is enough); otherwise the CLI's settings may not reach the daemon, which keeps using its own view of the configuration (built-in defaults when no file exists). The CLI reports any mismatch and exits non-zero; its local file has still been saved. Fix the shared volume, rerun the configuration command, and confirm success. The bundled `k8s-sidecar-example.yaml` already wires this shared volume up.

[Back to the quick start](index.md)
