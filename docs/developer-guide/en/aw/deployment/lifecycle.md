# Service and container lifecycle

[中文版](../../../zh/aw/deployment/lifecycle.md)

## Startup and persistence

Install matching AW, Providers and pinned Agent versions into the image. Prepare native profiles and model credentials, then launch the application with `aw run`.
Install Hermes plugins into the actual runtime profile. Validate [native behavior](../validation.md) before accepting application traffic.

| Resource | Deployment |
| --- | --- |
| Binaries, scripts, default configuration | Image or read-only mount |
| Editable configuration | Store outside the disposable container layer |
| `daemon.state_dir` | Writable absolute path, runtime UID ownership, mode `0700`; parent owned by that UID and protected from other writers |
| `state_dir/journal` | Persist when history is needed; stores call metadata only |
| Socket, locks, `launch-*`, bindings | Recreate each run; cannot restore sessions |
| Native profile, workspace, backend data | Managed independently by framework or Provider |

`endpoint: auto` with explicit state_dir uses its `aw.sock`. With both fields auto, use `XDG_RUNTIME_DIR`, falling back to `/tmp/aw-UID`.
Give each independent daemon a separate state directory. Persistent volumes must support `fsync`.

`startup: on_demand` starts the service when needed; `external` requires an existing service. Use foreground service startup with an external supervisor.

```bash
aw service serve --config /absolute/aw.yaml --state-dir /absolute/private/state
```

Service reuse requires matching protocol and startup configuration. After edits, [update the policy](policy-updates.md) or stop the old service before restarting.

## Prepare before accepting traffic

Keep separate readiness checks for the AW service, configured Provider backends
and the actual native request object. A reachable backend socket can precede
scanner initialization; a running SDK daemon can precede Query or session
initialization. The application or its supervisor owns the final traffic gate.

Start independent services concurrently using their deployed identities,
configuration and data directories. Retain authenticated backend checks and AW
audit health checks. Once the framework's native daemon is ready, initialize a
real request object through its admitted AW factory while warming the scanners
used by that target. On a CPU-limited container, this staging avoids competing
with the daemon's initial module loading. Measure both timings before choosing
the application's startup order.

For [Qoder SDK](../agents/qoder-sdk.md), `bridge.startup({options})` prepares one
actual Query without a prompt. Reuse the request's daemon, cwd, model, settings
and permissions. The [sec-core input warmup](../providers/sec-core.md#warm-input-scanners)
prepares the configured input scanner independently. Other frameworks retain
their documented session/client factories and native readiness checks.

Accept traffic only after all required preparations succeed. Join concurrent
preparations on failure and close any created Query/session, including unused
warm objects. Stop admission and drain these objects before a policy update or
shutdown. Readiness and warmup never replace per-request Hook checks.

Record launch-to-daemon-ready, launch-to-request-and-scanners-ready and first
response latency separately. Include service startup in cold-start measurements;
work moved before traffic admission still contributes to total startup time.
The two-second managed-child admission budget includes synchronous audit writes;
an unavailable or slow audit store can prevent the Agent from reaching `exec`.

## Stop and upgrade

Stop dispatch, drain tasks and close SDK clients, then exit the Agent and run `aw service stop --config FILE`.
Wait for the recorded daemon PID to exit. After forced termination, restart in the original private directory to recover the service endpoints and retain the journal. See [local service recovery](../local-service.md).

CLI and daemon use `aw-service/v1alpha7`. Stop old services with the old binary before upgrading or rolling both binaries back together.
Configuration and Provider protocols remain `aw/v1alpha1` and `aw-provider/v1alpha2`. Use new state directories for cross-version upgrades; retain old configuration and data for rollback.

## Set the Agent shutdown grace period

`spec.agents.<target>.shutdown_grace_ms` accepts 1..120000 ms, default 2000.
For example, `15000` gives the launcher 15 seconds after first forwarding an external shutdown signal before forced cleanup of its owned process group. Repeated signals do not extend the timer.

Qoder SDK workers in ordinary and `--reloadable` mode receive external signals
at the worker PID first, so their signal handler can close Queries and the native daemon in order. Use a
foreground worker with TERM/INT handlers; keep it alive until cleanup completes.
Other launch modes forward to the process group. Terminal-generated signals
still follow the kernel foreground group; deploy these services without a TTY.
The supervisor must deliver its initial stop signal only to the `aw run` PID.
Broadcasting to a cgroup or a process group containing SDK children bypasses
worker-first forwarding. With systemd, use `KillMode=mixed` so initial TERM goes
to the main launcher PID and final KILL covers the cgroup; allow the full drain
budget in `TimeoutStopSec`.
All modes forcibly clean the owned group when the worker exits or time expires.

This controls foreground launcher shutdown by external signal. Internal readiness/lifecycle failure retains a two-second grace; natural exit immediately cleans up remaining children.
`aw service stop` and externally attached processes have separate lifecycle controls. Coordinate application drain deadlines with the container shutdown budget.
Changes require launcher restart. Old AW versions reject this field; remove it when rolling configuration back.

## Budget a resident SDK container

The [SDK security example](../../../../../src/aw/crates/aw-service/examples/aw.sdk-security.yaml)
sets the Qoder SDK target to `shutdown_grace_ms: 90000`. Each Query's cleanup
phases share a 60-second budget. After that phase, daemon
credential callbacks have a separate budget of up to 12 seconds; native daemon
shutdown follows. A 10-second launcher or 15-second supervisor
can kill the worker before these operations finish. Updating the AW binary alone
leaves existing deployment deadlines unchanged.

Use nested deadlines and keep the services available while the application drains.
For a supervisor that stops the application, AW and sec-core sequentially:

| Layer | Example budget |
| --- | --- |
| Application: stop dispatch, close managed SDK daemon | Within the target's 90 seconds |
| `aw run`: `shutdown_grace_ms` | 90000 ms |
| Supervisor: wait for the application's `aw run` group | 95 seconds |
| Supervisor: stop AW, then sec-core | 5 seconds, then 75 seconds |
| Container: complete all stages plus margin | 185 seconds |

```bash
docker stop --time 185 CONTAINER
```

For this sequential supervisor, set Kubernetes Pod
`terminationGracePeriodSeconds: 185` (or longer) and Compose
`stop_grace_period: 185s`. Kubernetes' default 30 seconds would interrupt the
90-second AW grace period. Include any preStop work in the outer budget.

The outer total follows the deployed supervisor's actual stop order. Set its
application grace and the target configuration together; restarting the launcher
activates the change. For Qoder, call the managed `daemon.stop()` after closing
request admission: it closes its owned Queries and still attempts native daemon
shutdown when a Query close fails. Handle its rejection as failed cleanup.
Avoid a preceding fail-fast `Promise.all(query.close())` that skips `daemon.stop()`
on the first rejection.

A backend failure must fence new work immediately. The external-signal grace lets
already-owned cleanup finish; internal readiness/lifecycle failure keeps its short
forced-cleanup deadline. Do not release credentials or assets when cleanup is
uncertain. Record SDK cleanup completion separately from process exit: exit 143
or 70 alone cannot establish that callbacks drained. Before deploying, test a
warmed worker with an open Query under TERM/INT, backend loss, a slow finalizer and
an expired deadline; verify SDK completion, process reaping and runtime-file removal.

## Concurrent service budgets

Pi/Claude resident paths reclaim completed Hook state and admit active resources. These defaults each accept 1..4096.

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
| bindings | Hosts and preparing, idle or draining clients |
| events | Live Hook events |
| calls | Active Provider invocations |
| connections | Active service connections including control RPC; 16 additional connections reserve control and cleanup access |
| invocations_per_binding | Active model tool invocations for one resident client |

Inspect `resources.limits`, `resources.usage`, `peak_invocations_per_binding`, `admission_rejections` and `rejection_reasons` in `aw service status`. Drain and restart the service after changing limits.
Legacy task entrypoints and restricted Qoder SDK retain the 1024 native event association limit per instance; restart the instance on `native_event_limit`.
Set audit disk and SDK history retention separately. See the [resident SDK contract](../../../../../src/aw/docs/design/en/adapters/resident-sdk.md).
