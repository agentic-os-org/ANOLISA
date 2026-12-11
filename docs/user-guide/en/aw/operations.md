# Routine operations

[中文版](../../zh/aw/operations.md)

## Inspect and stop

```bash
aw service status --config "$HOME/aw/aw.yaml"
aw inspect --config "$HOME/aw/aw.yaml" --json
aw service stop --config "$HOME/aw/aw.yaml"
```

`status` lists instances; `inspect` shows Provider summaries. Exit all Agents sharing this configuration before stopping AW, then use `status` to confirm shutdown. sec-core and AgentSight services have their own owners.

Resident Pi/Claude SDK, Qoder SDK and QwenPaw tasks expose
`instances[].scope_validity` in status. `native_alive` reports worker liveness;
`covered_bridge` reports the monitored AW path. A `failed` bridge blocks covered
calls while independent healthy tasks continue. Drain and close the failed task,
then create a new managed task. Unconfirmed native cleanup requires restarting
its owner. Calls are never replayed automatically; capabilities outside AW
coverage retain native behavior.

`inspect --json` includes `service.resident_scopes` counts for `native_alive`,
`ready`, `failed`, `pending` and `unmonitored`. Startup readiness alone does not
prove continuing validity. Idle checks run two seconds after the prior check
finishes; the service blocks scopes without a successful check for fifteen
seconds. `null` means the connected service did not supply these counts.

## Check installation

For local Provider extensions, reuse `AW_EXTENSION_PREFIX` from installation.

```bash
aw list --installed --prefix "$AW_EXTENSION_PREFIX"
aw doctor --prefix "$AW_EXTENSION_PREFIX"
```

`list` reads Provider extension records; `doctor` checks missing, modified or incorrectly permissioned files. A successful check exits 0; file issues exit 1 and list the affected paths. AW CLI and backend installations remain managed by their original installer or native package manager.

## Upgrade and uninstall

1. Exit the Agent and stop the service with the old AW binary and configuration.
2. Back up configuration and state. Upgrade the AW CLI and backends through their original installer; [install](installation.md) new Provider bundles into a new extension directory.
3. Generate configuration with the new paths, use a new state directory and verify an actual tool call.
4. Retain the old installation and backups. Before switching back to the old CLI, use the new CLI to uninstall the new-prefix Provider extensions. The old CLI validates the entire shared user database and cannot query or uninstall even an old prefix while any v1alpha2 records remain. After removing those records, stop the new service and restore the old paths and configuration. To retain the new installation, keep using the new CLI or isolate its package database.

An old prefix containing `.aw-packages` can remain registered in the same user
database while you install into a new directory. AW preserves its records and
files. Check the new installation with `--prefix "$AW_EXTENSION_PREFIX"`;
operations explicitly targeting the old prefix reject its metadata. Use the
old CLI to manage that installation. A global `doctor` still reports its
unsupported metadata.

Remove locally managed Provider extensions with:

```bash
aw uninstall --prefix "$AW_EXTENSION_PREFIX" --yes
```

Root-managed extensions require `sudo` and explicit `--scope system`. External configuration, audit and Agent data remain; the command does not remove the AW CLI, backends or their services. Stop any AW process holding package files before retrying.
If `doctor` or uninstall reports modified or missing files, inspect the affected paths and preview removal with `--keep-changed`:

```bash
aw uninstall --prefix "$AW_EXTENSION_PREFIX" --keep-changed --dry-run
aw uninstall --prefix "$AW_EXTENSION_PREFIX" --keep-changed --yes
```

This removes the selected package records and unchanged files. Changed content, modes, file types and symlinks stay untouched; missing paths are left missing. The preview lists `KEEP PATH` entries and successful removal lists `KEPT PATH` entries. Add package IDs after `uninstall` to select packages; without IDs, all packages at the prefix are selected. Remaining dependencies, access errors and unsafe installation directories still block removal.

The empty registration and lock remain. If the entire prefix is missing, AW recreates these metadata files while clearing the package records. Preserved files become user-owned: move or remove any conflicting paths before reinstalling, or choose a new prefix.

For `needs_recovery`, stop package writers and follow [package recovery](../../../developer-guide/en/aw/reference/packages.md).

## Data and troubleshooting

`state_dir/journal` stores AW call metadata. See Tokenless [data and privacy](tokenless.md#data-and-privacy) for text retention.

| Symptom | Action |
| --- | --- |
| Validation passes but launch fails | Check the reported Agent version, executable path and Provider configuration |
| Claude Python SDK startup reports `command execution deadline exceeded` during preflight | Check Python startup and APM initialization in the configured interpreter's environment |
| Edits do not take effect | Exit the Agent, stop the old service with its original configuration, then restart |
| Unsafe configuration or directory | Use a private directory owned by the current user; avoid symlinks when editing |
| Service protocol mismatch | Stop the service with the old binary, then use the new AW consistently |
| Socket remains after forced exit | Restart in the same private state directory. Direct and on-demand starts recover owned, refused endpoints and retain the journal |
| `native_event_limit` | Restart the AW-managed Agent instance; a new native session does not reset its count |
| Empty compression statistics | Confirm supported tool calls occurred and check recording settings |

AW's internal Python helpers return version metadata and JSON through a private pipe.
Startup messages on stdout are captured separately. AW stops the probe if its result
exceeds the byte limit. For runtime discovery, AW sets `OTEL_SDK_DISABLED=true` and
removes `PYTHONPATH` entries ending in `opentelemetry/instrumentation/auto_instrumentation`.
Hermes reads dotenv settings, plugin selections and the hook callback timeout in the
application's environment. The launched application keeps its original instrumentation
settings and import paths.

QwenPaw uses the console interpreter to inspect a generated entry and read its literal
version in one probe. A forwarding wrapper can print startup messages or report its own
version. For a custom launcher or a generated console whose version cannot be read
statically, AW runs the original
command with `--version` in the application's environment. Its stdout must contain
only `QwenPaw, version <version>`. Console inspection and any fallback share one five-second deadline.

For the Claude Python SDK and AgentScope, `aw run` and `aw instance prepare` allow 15 seconds
for the version probe, including interpreter startup. The bundled Claude CLI's `--version`
command has its own 4-second limit. Enabling `security.violation` adds a separate
15-second Claude fingerprint probe.

Use `aw --help` and `aw commands` to discover commands. `aw completion bash` (or `zsh`, `fish`) prints a completion script.
See the [CLI reference](../../../developer-guide/en/aw/reference/cli.md) for automation reports and [deployment guide](../../../developer-guide/en/aw/deployment/lifecycle.md) for persistence and capacity.
