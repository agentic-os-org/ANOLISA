# Service and container lifecycle

[中文版](../../../zh/aw/deployment/lifecycle.md)

Use this guide to plan container mounts, startup readiness, graceful shutdown budgets, and concurrency limits for AW services and resident SDK workers.

## Startup and persistence

Install matching AW, Provider, and pinned Agent versions in your image, prepare native profiles and credentials (install Hermes plugins into the runtime profile), and verify [native behavior](../validation.md) before accepting traffic.

| Resource | Recommended mount / storage |
| --- | --- |
| Binaries, scripts, default config | Image layer or read-only mount |
| Editable configuration | Persistent mount outside disposable container layers |
| `daemon.state_dir` | Writable absolute path, runtime UID owner, mode `0700` (parent owned by same UID, not group/other writable; volume must support `fsync`; one directory per daemon) |
| `state_dir/journal` | Persist when audit history is required (metadata only) |
| Sockets, locks, `launch-*`, bindings | Ephemeral; recreated on each start (cannot restore sessions) |
| Native profile, workspace, backend data | Managed by the framework or Provider |

- `endpoint: auto` uses `<state_dir>/aw.sock` when `state_dir` is explicit, or `$XDG_RUNTIME_DIR` (fallback `/tmp/aw-<UID>`) when both are `auto`.
- Use `startup: on_demand` for automatic startup or `external` with a supervised foreground daemon:

```bash
aw service serve --config /absolute/aw.yaml --state-dir /absolute/private/state
```

Service reuse requires matching protocol (`aw-service/v1alpha7`) and startup configuration. After config edits, run [Policy updates](policy-updates.md) or stop the old service before restarting.

## Prepare before accepting traffic

Check three readiness stages separately—the supervisor or application owns the final traffic gate:

1. **Services**: Start AW and independent Provider backends concurrently using their deployed identities and sockets, keeping auth and AW audit health checks active.
2. **Native request object + scanner warmup**: Once the framework daemon is ready, initialize a real request object through its AW factory (e.g. `bridge.startup({options})` for [Qoder SDK](../agents/qoder-sdk.md)) while running [sec-core input warmup](../providers/sec-core.md#warm-input-scanners). On CPU-constrained containers, stage after initial daemon loading.
3. **Gate traffic**: Accept traffic only after all required preparations succeed. On failure, close created warm objects. Drain and close warm objects before policy updates or shutdown.

Note: the 2-second managed-child admission budget includes synchronous audit writes; slow or unavailable audit storage can block Agent startup before `exec`.

## Stop and upgrade

1. Stop traffic dispatch, drain active tasks, close SDK clients, and exit all Agents.
2. Run `aw service stop --config FILE` and wait for the recorded daemon PID to exit. (After a crash, restart in the same private state directory to reclaim refused sockets and keep the journal; see [Local service recovery](../local-service.md).)
3. For upgrades or rollbacks, stop old services with the old `aw` binary before swapping CLI and daemon together (`aw-service/v1alpha7`; configs/Providers remain `aw/v1alpha1` and `aw-provider/v1alpha2`). Use a fresh state directory for cross-version upgrades and keep backups for rollback.

## Set the Agent shutdown grace period

`spec.agents.<target>.shutdown_grace_ms` (`1..120000` ms, default `2000`) bounds how long `aw run` waits after forwarding the first external stop signal before forcibly killing its process group (repeated signals do not extend the timer).

- **Worker-first delivery (Qoder SDK)**: In ordinary and `--reloadable` modes, `aw run` signals the worker PID first so its `TERM`/`INT` handler can close Queries and its native daemon in order. Deploy without a TTY and send the initial stop signal only to the `aw run` PID (`KillMode=mixed` and full `TimeoutStopSec` in systemd).
- **Other modes & boundaries**: Other modes signal the process group directly. Internal readiness/lifecycle failures keep a 2-second grace; natural exit reaps remaining children immediately. Changing `shutdown_grace_ms` requires restarting `aw run` (remove the field before downgrading to an older AW version).

## Budget a resident SDK container

[aw.sdk-security.yaml](../../../../../src/aw/crates/aw-service/examples/aw.sdk-security.yaml) sets `shutdown_grace_ms: 90000` for Qoder SDK (`60 s` Query cleanup + `12 s` credential callbacks + daemon shutdown). Keep outer supervisor budgets larger than inner layers and keep AW and `sec-core` running while the app drains:

| Layer | Example budget |
| --- | --- |
| Application drain (stop dispatch, call managed `daemon.stop()`) | Within `90 s` |
| `aw run`: `shutdown_grace_ms` | `90000` ms |
| Supervisor wait for `aw run` group | `95 s` |
| Supervisor stop AW, then `sec-core` | `5 s`, then `75 s` |
| Container total (`docker stop --time 185 CONTAINER`, K8s `terminationGracePeriodSeconds: 185`, Compose `stop_grace_period: 185s`) | `185 s` (include any `preStop` hook) |

```bash
docker stop --time 185 CONTAINER
```

For Qoder, call `daemon.stop()` after closing admission (do not gate it behind fail-fast `Promise.all(query.close())`, which skips daemon shutdown on the first error). Track SDK cleanup completion explicitly—exit code `143` or `70` alone does not prove callbacks drained.

## Concurrent service budgets

Tune `spec.daemon.limits` (`1..4096` per field; defaults shown below) for Pi and Claude resident workers:

```yaml
spec:
  daemon:
    limits:
      bindings: 64
      events: 128
      calls: 64
      connections: 128
      invocations_per_binding: 256
```

| Field | Counted resource |
| --- | --- |
| `bindings` | Hosts plus preparing, idle, or draining clients |
| `events` | Live Hook events |
| `calls` | Active Provider invocations |
| `connections` | Active service connections (`16` extra reserved for control/cleanup) |
| `invocations_per_binding` | Active tool invocations per resident client |

Monitor `resources.limits`, `resources.usage`, `peak_invocations_per_binding`, `admission_rejections`, and `rejection_reasons` in `aw service status`. Drain and restart the service after editing limits. Legacy task entrypoints and restricted Qoder SDK keep a `1024` native-event cap per instance (restart on `native_event_limit`). See [Resident SDK contract](../../../../../src/aw/docs/design/en/adapters/resident-sdk.md).
