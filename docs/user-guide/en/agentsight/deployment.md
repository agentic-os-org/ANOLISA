# AgentSight Deployment

[中文版](../../zh/agentsight/deployment.md)

AgentSight runs as two workers: `agentsight trace` (eBPF capture, needs root) and
`agentsight serve` (API + Dashboard). Every deployment form below is a different way to start those
two.

## Requirements

| Requirement | Value |
|---|---|
| OS | Linux x86_64 or ARM64 (raw package) |
| Kernel | >= 5.8 with BTF (`/sys/kernel/btf/vmlinux` must exist) |
| Privileges | root, or `CAP_BPF` + `CAP_PERFMON` |
| Build toolchain (source only) | Rust >= 1.80, clang/llvm >= 15, libbpf >= 0.8, Node.js for the Dashboard |

clang 14 and older optimise away a length clamp the eBPF verifier requires, so `sslsniff` and
`tcpsniff` fail to load. Use clang 15+ when building from source.

ARM64 package and CLI validation does not establish eBPF compatibility with a particular kernel.

## Packaged install with systemd (recommended)

```bash
sudo anolisa install agentsight        # or: sudo yum install agentsight
sudo systemctl enable --now agentsight.service
```

Two units are installed:

| Unit | Role |
|---|---|
| `agentsight.service` | Runs `/usr/bin/agentsight-start`, which supervises `agentsight trace` and `agentsight serve --host 0.0.0.0` |
| `agentsight-enforcer.service` | Optional ActPlane enforcement daemon; requested by the main unit and required for the Risk Enforcement page |

On Linux 7.0.x, the packaged launcher skips the enforcer because its eBPF programs can be rejected by
that kernel's verifier. `trace` and `serve` still start normally. No enforcer-backed security auditing or
blocking is available in this mode. A direct systemd start of the enforcer also skips it and logs the
reason; starting the unit successfully does not mean the enforcer is running. On other kernel versions,
the default roles and startup ordering are unchanged. Genuine enforcer failures are limited to three
start attempts in five minutes; this limit does not apply to the observability unit.

What the packaged unit gives you:

- `Restart=always` with `RestartSec=10` and no start rate limit, so a repeated crash or OOM kill can
  never leave the host permanently unobserved. The trade-off is visible: a service that cannot start
  at all keeps retrying every 10 s and says so in the journal, rather than going quiet;
- `OOMPolicy=continue`, so one OOM-killed worker does not tear down the whole unit — the supervisor
  stops its sibling and exits, and `Restart=always` brings both back. Requires systemd 243+; older
  releases (Anolis 8 / systemd 239) log an unknown-key warning, ignore the directive and fall back to
  stopping the unit, which `Restart=always` still recovers from;
- `CPUQuota=30%` and `MemoryMax=350M`, sized for the default `runtime_limits`;
- `UMask=0077`, so data under `/var/log/sysak/.agentsight` is root-only;
- `systemctl reload` sends `SIGHUP`, and the supervisor restarts both workers so they re-read
  `config.json` — no full restart needed.

```bash
systemctl status agentsight.service
journalctl -u agentsight.service -n 50 --no-pager
sudo systemctl reload agentsight.service     # after editing config.json
```

Because the unit binds the Dashboard to `0.0.0.0`, restrict TCP 7396 in your firewall or cloud
security group before exposing the host.

### Enable system-level file deletion protection

These instructions do not apply on Linux 7.0.x, where the packaged launcher skips the enforcer.

The packaged enforcer unit defaults to `ACTPLANE_PINNED_PROFILE=credential-exfiltration`.
It retains credential-to-network blocking but does not reserve the write-rule hooks needed
for file deletion protection. Even with BPF-LSM active, `ready=true` does not imply
`capabilities.file_delete_guard=true`. When protection is unavailable, the startup log
reports the requested profile and activation requirements. SecCore continues to reject
Apply with `AGENTSIGHT_FILE_DELETE_GUARD_UNAVAILABLE`; it does not silently allow it.

For a dedicated cgroup file guard, set `ACTPLANE_PINNED_PROFILE=cgroup-only` to skip
the PID engine and its BPF maps. Supply a private `AGENTSIGHT_CGROUP_CONFIG`.
Use `--no-default-features --features cgroup-file-guard` when building
`agentsight-enforcer` to omit PID objects from the binary. This build requires
the cgroup-only profile. A build with `actplane,cgroup-file-guard` also supports
the profile. The holder and worker stay active. Keep a separate service for
PID policies and credential-to-network blocking if you need those protections.

To reduce the enforcer binary size, replace `--release` with
`--profile enforcer-compact` in the Cargo build command for `agentsight-enforcer`.
Keep the same features. Cargo writes the binary to
`target/enforcer-compact/agentsight-enforcer` by default. Link-time optimization
can increase build time.

Before activation, verify that `/sys/kernel/security/lsm` lists `bpf`. The enforcer and
its target may share either the host's initial PID namespace or a container's default PID
namespace; `hostPID: true` / `--pid=host` is not required for a same-container target. The
`agent-file-guard` profile supplies file protection hooks, but switching to it removes
`credential-exfiltration` credential-to-network blocking. These profiles are not independent
switches that can be enabled together.
Schedule a maintenance window and retain the original binding configuration: switching
rebuilds an incompatible pinned engine, and restarting clears runtime bindings, leaving a
protection gap during the transition.

```bash
sudo systemctl edit agentsight-enforcer.service
```

Save this drop-in:

```ini
[Service]
Environment=ACTPLANE_PINNED_PROFILE=agent-file-guard
```

```bash
sudo systemctl daemon-reload
sudo systemctl restart agentsight-enforcer.service
sudo journalctl -u agentsight-enforcer.service -n 50 --no-pager

# This loopback GET health check needs no token and does not apply policies
curl --fail --silent --show-error \
  http://127.0.0.1:7396/api/enforcement/health
```

This token-free example only applies to a loopback GET. Remote requests and policy
mutations require the existing [Dashboard authentication](data-and-storage.md) credential.

After verifying `ready=true` and `capabilities.file_delete_guard=true`, re-apply file
deletion protection bindings through SecCore. If the capability remains false, check
BPF-LSM, the selected profile, and engine load logs; do not bypass the capability gate.
`/run/agentsight/enforcer.sock` uses an internal versioned protocol, not HTTP for
`curl --unix-socket`. To roll back, set the same drop-in back to `credential-exfiltration`,
restart the enforcer, and re-apply the original bindings. Restarting only the enforcer
does not require stopping AgentSight capture or the Dashboard.

### Recover a crashed pre-5.15 tracepoint holder

On kernels before 5.15, the installing enforcer keeps tracepoints attached and pins a
`tp_holder_<kernel-pid>_<start>` marker under the ActPlane pin root (by default,
`/sys/fs/bpf/actplane/v1`). After a crash, a restart in a nested or container-default PID
namespace may be unable to prove whether that holder is still alive. Startup then fails with
recovery guidance and leaves the pin root unchanged; an invisible holder is never treated as
stale automatically.

Stop the previous enforcer from the host or the PID namespace where it ran, and confirm that
the old holder process has exited. Only after confirming that no holder remains, manually
remove the stale ActPlane pin root (or the root configured by `ACTPLANE_BPF_PIN_ROOT`), restart
the enforcer, and verify the health and startup log again. Never remove a shared pin root merely
because the marker's process is invisible from the current container.

## Foreground run for troubleshooting

Only one tracer should run at a time, so stop the service first:

```bash
sudo systemctl stop agentsight.service

# terminal 1
sudo agentsight trace -v

# terminal 2
sudo agentsight serve
```

Restore normal operation with `sudo systemctl start agentsight.service`.

## Source build

```bash
cd src/agentsight

# Anolis / Alibaba Cloud Linux / CentOS / RHEL
sudo yum install -y openssl-devel elfutils-libelf-devel perl-IPC-Cmd libbpf-devel clang llvm bpftool

make build-all          # Dashboard frontend + agentsight + agentsight-enforcer
sudo ./target/release/agentsight trace &
sudo ./target/release/agentsight serve --host 0.0.0.0
```

Capture and analysis run directly from the checkout. Risk Enforcement additionally needs the
enforcer daemon running; building it does not start it.

### Install the source build as a service

To install the built runtime and manage it with systemd instead:

```bash
sudo make install-core
sudo systemctl daemon-reload
sudo systemctl enable --now agentsight.service
```

## Containers and sidecars

### Preview session file protection

Session protection defaults to off. An unset or empty `AGENTSIGHT_SESSION_ENABLED`,
`0`, or `false` keeps PID and cgroup enforcement unchanged. The daemon warns and
ignores inherited `AGENTSIGHT_SESSION_CONFIG` and `AGENTSIGHT_SESSION_BOOTSTRAP_FD`
in this mode.

To enable session protection, build `agentsight-enforcer` with
`--no-default-features --features actplane,cgroup-session-guard` and set
`AGENTSIGHT_SESSION_ENABLED=1` (or `true`) on the holder. Existing preview deployments
must add this switch. Any other nonempty value is invalid. When enabled, startup
fails if the feature, holder configuration, or session configuration is missing.
Provide the holder with a private `AGENTSIGHT_CGROUP_CONFIG` and an owner-only
`AGENTSIGHT_SESSION_CONFIG`. Share the carrier socket only with the target runtime.
Set `runtime_uid` and an absolute `carrier_socket` path for direct delivery.
AW maps the file descriptor and acknowledges receipt over the same Unix socket.

For one AW SDK application and one runtime, set `aw_socket`, `aw_target` and
`managed_directories` in the session configuration. Omit `instances` and skip
`register_instance`. Start the dedicated AW Service first and bind-mount its
private `aw.sock` into a holder-controlled directory. The service and application
must share a UID and PID namespace. Restrict admission to the trusted runtime.
If the holder runs under a different UID, allow its child to clear supplementary
groups and switch GID and UID. Run the application directly in the registered
cgroup v1 memory root. Remount the socket and recreate the holder after AW restarts.
If admission cannot be restricted, supply trusted process proofs in `instances`
and call `register_instance`.

Check `coverage_ready` on each applied policy. The session rules add restrictions
to the container baseline. Unconfigured sessions with valid markers retain that
baseline. The holder checks file mappings at `mmap` and checks new permissions
at `mprotect`, including write access to shared mappings. A policy change cannot
revoke permissions already granted to an existing mapping.

Register the runtime again after it restarts. If registration fails after the
holder reserves the runtime identity, a retry can hit the retained reservation.
Keep the workload stopped, restart the holder, then restore the container
baseline and session policies. Verify `coverage_ready` before resuming work.

eBPF probes need capabilities the default container profile does not grant:

```bash
docker run --cap-add CAP_BPF --cap-add CAP_PERFMON \
  -v /sys/kernel/btf:/sys/kernel/btf:ro \
  -p 7396:7396 <image>
```

The ANOLISA container entrypoint (`distribution/docker/docker-entrypoint.sh`) already follows this rule: it
checks for `cap_bpf`/`cap_sys_admin`, starts `agentsight-start` when they are present, and otherwise
prints the exact `docker run` flags to add instead of failing silently.

On kernels that still charge BPF maps to `RLIMIT_MEMLOCK` (before 5.11, and vendor 5.10 kernels such
as Alibaba Cloud Linux 5.10), the 64 KiB container default is far too small and probe creation fails
with `EPERM`. `agentsight trace` raises the limit itself when it holds `CAP_SYS_RESOURCE`, so add
`--cap-add CAP_SYS_RESOURCE` (Kubernetes: `SYS_RESOURCE`), or start the container with
`--ulimit memlock=-1`. When neither is possible, the probe creation error states the effective limit
and these remedies.

For a Kubernetes sidecar, the same three things matter:

1. capabilities — `securityContext.capabilities.add: ["BPF", "PERFMON"]` (plus `SYS_RESOURCE` on the
   memlock-charging kernels above), or `privileged: true` on platforms that do not support
   fine-grained eBPF capabilities;
2. host visibility — the sidecar must share the Agent container's PID namespace
   (`shareProcessNamespace: true`) so it can see Agent processes and attach uprobes;
3. BTF — mount `/sys/kernel/btf` read-only from the host.

**Persistence (mandatory)**: mount a volume at `/var/log/sysak/.agentsight`, or every container restart wipes
all captured data — the writable layer is recreated from the image on restart (`kubectl exec ... pkill`, OOM,
image updates, node drains all trigger it). Prefer `hostPath` for host-scoped observation data; use a PVC only
when the data truly needs to follow the pod across nodes (note the data then lives and dies with the pod);
`emptyDir` survives container restarts but not pod recreation.

```yaml
# sidecar reference shape (excerpt)
volumes:
  - name: agentsight-data
    hostPath:
      path: /var/log/sysak/.agentsight
      type: DirectoryOrCreate
containers:
  - name: agentsight
    # ...capabilities / shareProcessNamespace as above
    volumeMounts:
      - name: agentsight-data
        mountPath: /var/log/sysak/.agentsight
```

> Permission note: the databases contain full prompts and responses. `DirectoryOrCreate` creates the host
> directory root-owned with mode 0755, and the sidecar does not inherit the packaged service's `UMask=0077`.
> Pre-create the directory with `chmod 700` (or tighten it from an initContainer) before production use so
> other host users cannot read conversation content.

Keep the Dashboard port inside the cluster and reach it through a Service or port-forward rather
than exposing 7396 publicly.

## Kubernetes DaemonSet (node-wide)

A DaemonSet gives you one AgentSight pod per node observing every Agent process on that node —
the sidecar form above watches one pod, this form watches the whole machine. The manifest lives at
`src/agentsight/packaging/k8s/daemonset.yaml`; build the image with
`src/agentsight/packaging/docker/Dockerfile`, push it to your registry, and set the `image:` field
accordingly.

How it works: `hostPID: true` places the pod in the host PID namespace and the probes attach
host-wide (uprobes register by inode, so Agent binaries inside other pods are covered), while PID
attribution stays correct because AgentSight reports PIDs in the observer namespace.

```bash
kubectl apply -f src/agentsight/packaging/k8s/daemonset.yaml
kubectl -n agentsight rollout status ds/agentsight
kubectl -n agentsight port-forward ds/agentsight 7396:7396   # then open http://localhost:7396
```

The manifest requests `BPF` + `PERFMON` + `SYS_PTRACE` + `SYS_RESOURCE` capabilities (`SYS_PTRACE` is
needed to read `/proc/<pid>/maps` of another uid's process once it is non-dumpable; without it such
Agents are silently skipped. `SYS_RESOURCE` lets AgentSight lift `RLIMIT_MEMLOCK` on memlock-charging
kernels), mounts host `/sys/kernel/btf` read-only, and persists data to hostPath
`/var/log/sysak`; resource limits mirror the packaged systemd unit (300m CPU / 350Mi memory). It
talks to no Kubernetes API, so no RBAC is needed. The pod runs only the trace and serve workers
(`agentsight-start`), so the Risk Enforcement page has no data in this form. To override
`config.json`, create the `agentsight-config` ConfigMap from the shipped default and uncomment the
marked blocks in the manifest.

A hostPID-free form (bind-mounting the host procfs instead) is planned once the procfs-root work
lands; it is not available yet — keep `hostPID: true` until then.

## macOS

macOS builds contain no eBPF. The following commands are available.

| Command | Behaviour on macOS |
|---|---|
| `agentsight trace` | Optionally samples process resources and scans local Agent JSONL session files, converts them to ATIF v1.7, stores them in `trajectories.db` |
| `agentsight serve` | Dashboard and trajectory viewer over that database |
| `agentsight check-writes` | Checks one local file for repeated truncation and refill |

```bash
cd src/agentsight && make build-mac
./target/release/agentsight trace     # terminal 1
./target/release/agentsight serve     # terminal 2
```

Pass the same `--config` to trace and serve for resource monitoring, and Token/audit/interruption commands are unavailable.

## Upgrade

```bash
sudo systemctl stop agentsight.service
sudo yum update agentsight            # or: sudo anolisa install agentsight
sudo systemctl start agentsight.service
agentsight --version
```

RPM keeps your `/etc/agentsight/config.json` (`%config(noreplace)`). If the new release bumps
`schema_version`, AgentSight copies your file to `config.json.bak.<unix-seconds>` on the next start
and writes a merged one: current defaults with your top-level customisations overlaid, so your Agent
rules survive the upgrade. Databases carry over; no migration step is needed.

## Uninstall

```bash
sudo systemctl disable --now agentsight.service
sudo yum remove agentsight             # or: sudo anolisa uninstall agentsight

# optional: drop collected data
sudo rm -rf /var/log/sysak/.agentsight
```

## Hardening checklist

| Item | Recommendation |
|---|---|
| Dashboard exposure | Keep `--host 127.0.0.1` where possible; otherwise firewall TCP 7396 |
| Authentication | Leave `server.auth.enabled` at `true`; the token file is `0600` and root-owned |
| Data directory | Leave the private umask in place; captured prompts and responses live there |
| Log export | Leave `runtime.sls_logtail_path` empty unless an external collector needs the events |
| Resource limits | Keep `CPUQuota`/`MemoryMax` from the packaged unit when running custom units |

## Related pages

- [Quick start](index.md) — first run
- [Configuration](configuration.md) — what to change after installing
- [Troubleshooting](troubleshooting.md) — probes that fail to load, missing data
