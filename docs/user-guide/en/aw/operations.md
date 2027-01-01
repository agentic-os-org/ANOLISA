# Routine operations

[中文版](../../zh/aw/operations.md)

Use this guide to inspect running AW services, check local Provider installations, upgrade or uninstall extensions, and troubleshoot common runtime errors.

## Inspect and stop

> [!IMPORTANT]
> Exit every Agent sharing `$HOME/aw/aw.yaml` before stopping the AW service. External `agent-sec-core` and AgentSight services keep their own lifecycles.

1. Check running instances, query Provider summaries, and stop the local service when finished.

   ```bash
   aw service status --config "$HOME/aw/aw.yaml"
   aw inspect --config "$HOME/aw/aw.yaml" --json
   aw service stop --config "$HOME/aw/aw.yaml"
   ```

2. Run `aw service status --config "$HOME/aw/aw.yaml"` again to confirm the service has stopped.

### Resident scope health (`scope_validity` and `resident_scopes`)

Resident Pi, Claude SDK, Qoder SDK, and QwenPaw tasks report `instances[].scope_validity` in `aw service status`, and `aw inspect --json` summarizes `service.resident_scopes` counts (`native_alive`, `ready`, `failed`, `pending`, `unmonitored`; `null` if an older service does not report them).

- `native_alive` indicates worker liveness; `covered_bridge` indicates the monitored AW path.
- Idle health checks run 2 seconds after the previous check finishes; the service blocks a scope after 15 seconds without a successful check.
- If `covered_bridge` enters `failed`, AW blocks covered calls on that task while healthy sibling tasks keep running. Drain and close the failed task, then start a new managed task. If native cleanup cannot be confirmed, restart the task owner. AW never replays failed calls automatically.

If a native QwenPaw Hook refuses a tool call, the tool stays unexecuted.
The Agent can continue the reply after the result checks. See
[QwenPaw resident behavior](../../../developer-guide/en/aw/agents/qwenpaw.md#resident-behavior-strict-output-skill-checks-and-compaction).

## Check installation

For local Provider extensions, check inventory and file integrity against your `AW_EXTENSION_PREFIX`:

```bash
aw list --installed --prefix "$AW_EXTENSION_PREFIX"
aw doctor --prefix "$AW_EXTENSION_PREFIX"
```

- `aw list` reads recorded Provider packages.
- `aw doctor` verifies missing, modified, or mis-permissioned files (exit `0` when clean; exit `1` with affected paths on errors).

AW CLI and backend installations remain managed by their original installers or OS package managers.

## Upgrade and uninstall

### Upgrade AW and local Provider extensions

1. Exit all Agents and stop the AW service with the old `aw` binary and old configuration.
2. Back up your configuration and state directory.
3. Upgrade the AW CLI and backends via their original installers, and [install](installation.md) new Provider bundles into a new extension prefix.
4. Generate new configuration using the new paths and a new state directory, then verify an actual tool call.
5. Keep the old installation and backups until verification passes.

> [!WARNING]
> **Rollback requirement**: Before switching back to an older `aw` CLI, uninstall new-prefix `v1alpha2` Provider extensions using the **new** CLI first. Older CLIs validate the entire shared user package database and reject all queries/uninstalls while any `v1alpha2` records exist. After removing them, stop the new service and restore the old paths and configuration.

An older prefix containing `.aw-packages` can stay in the shared user database while you install into a new prefix. Query the new prefix with `--prefix "$AW_EXTENSION_PREFIX"` (global `doctor` still flags unsupported legacy metadata; manage the old prefix with the old CLI).

### Uninstall local Provider extensions

Stop any AW process holding package files before uninstalling. For root-managed extensions, pass `sudo` and explicit `--scope system`.

1. Remove all recorded extensions in `$AW_EXTENSION_PREFIX` (add exact package IDs after `uninstall` to remove only specific packages):

   ```bash
   aw uninstall --prefix "$AW_EXTENSION_PREFIX" --yes
   ```

   External configuration, audit journals, Agent data, AW CLI, and backends are kept untouched.

2. If `aw doctor` or `aw uninstall` reports modified or missing files, preview and remove unchanged files while keeping modified paths with `--keep-changed`:

   ```bash
   aw uninstall --prefix "$AW_EXTENSION_PREFIX" --keep-changed --dry-run
   aw uninstall --prefix "$AW_EXTENSION_PREFIX" --keep-changed --yes
   ```

   Preview prints `KEEP PATH` lines and removal prints `KEPT PATH` lines. Changed files, modes, types, and symlinks become user-owned; move or delete conflicting paths before reinstalling into the same prefix, or pick a new prefix. Remaining dependencies, permission errors, and unsafe directories still block removal.

3. If `aw doctor` or an installer reports `needs_recovery`, stop package writers and follow [package recovery](../../../developer-guide/en/aw/reference/packages.md).

## Data and troubleshooting

`state_dir/journal` stores AW call metadata. See [Tokenless data and privacy](tokenless.md#data-and-privacy) for tool-text retention settings.

`aw-service` keeps the last 4,096 released audit chains. Ordinary chains and observation chains share this limit.
It automatically deletes older chains and their shadow records, including when the service restarts.
Active chains and lifecycle receipts used to detect duplicate requests are outside this limit.
During recovery, the service also keeps incomplete chains and records it cannot identify or verify.

For long-term storage, run [`aw audit-export`](../../../developer-guide/en/aw/reference/cli.md#public-audit-export) regularly.
Save each page outside the journal before the chain expires.
If the service deletes a chain before you finish, the next read with its cursor returns `history_missing`.

| Symptom / Condition | Cause | Action |
| --- | --- | --- |
| Validation passes, but `aw run` fails | Wrong Agent version, missing binary path, or Provider error | Check the reported Agent version, executable path, and Provider configuration. |
| Claude Python SDK preflight reports `command execution deadline exceeded` | Slow Python startup or APM auto-instrumentation | Check interpreter startup time and APM settings in the configured Python environment. |
| Configuration edits do not take effect | Old AW service is still running | Exit Agents, run `aw service stop` with the original config, and relaunch. |
| Unsafe configuration or directory error | Wrong owner, group/other write permissions, or symlink | Use a private directory owned by your user without symlinks. |
| Service protocol mismatch | Running service uses a different AW build | Stop the service with the old `aw` binary, then use the new `aw` binary consistently. |
| Stale socket left after forced exit | Previous service crashed or was killed | Relaunch in the same private state directory. AW recovers owned refused sockets and applies the retention limit. |
| `native_event_limit` error | Managed Agent hit its per-instance event cap | Restart the AW-managed Agent instance (a new native session alone does not reset the counter). |
| Empty Tokenless statistics | No eligible tool calls ran, or recording is off | Trigger a supported text tool call and check `TOKENLESS_STATS_ENABLED`. |

### Runtime probe timeouts and environment isolation

- **Python discovery**: AW probes return version JSON over a private pipe (capturing stdout separately and aborting if output exceeds the byte limit). During discovery only, AW sets `OTEL_SDK_DISABLED=true` and strips `PYTHONPATH` entries ending in `opentelemetry/instrumentation/auto_instrumentation`; the launched app keeps its own environment. Hermes reads dotenv, plugin selection, and hook timeout from the app environment.
- **QwenPaw version probe**: Inspects generated console scripts statically, falling back to `--version` (must print only `QwenPaw, version <version>` on stdout) within a shared 5-second deadline.
- **Claude Python SDK and AgentScope probes**: `aw run` and `aw instance prepare` allow 15 seconds for version probing; bundled Claude CLI `--version` has a 4-second cap; enabling `security.violation` adds a 15-second fingerprint probe.

Use `aw --help` to list public commands. Run `aw completion bash` to print a completion script. See [CLI automation](../../../developer-guide/en/aw/reference/cli.md) for command metadata and JSON reports and [lifecycle deployment](../../../developer-guide/en/aw/deployment/lifecycle.md) for persistence and capacity.
