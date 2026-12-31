# AgentSight integration reference

[中文版](../../zh/aw/agentsight.md)

Configure an optional AgentSight source under `spec.agents.<target>.evidence` so AW associates native callbacks with bounded AgentSight evidence automatically.
For first-time setup and daily checks, see the [AgentSight user guide](../../../user-guide/en/aw/observability.md).

Automatic observation covers Qoder CLI, OpenClaw, and Hermes (plus QwenPaw under restricted `--reloadable`). Ordinary Qoder SDK, QwenPaw, and Pi/Claude resident entrypoints require `evidence.mode: off`.
AW keeps its local audit when the source is unavailable; no action Provider or eBPF is required, and semantic evaluation is not enabled.

## Prerequisites and configuration

1. Install matching AW client, callback, and daemon binaries supporting `aw-service/v1alpha7` (see [Installation](../../../user-guide/en/aw/installation.md)). Before upgrading, exit sessions and stop old daemons with the old binary while preserving the journal. Provider stdio remains `aw-provider/v1alpha2`.
2. Deploy an independent AgentSight query service with authentication enabled (see [AgentSight deployment](../../../user-guide/en/agentsight/deployment.md)). AW validates auth-status and `ATIF-v1.7` without calling `/health` or gating on product version.
3. Add `evidence` under `spec.agents.<target>` (all fields below except `mode` are required; omitted `mode` defaults to `auto`):

```yaml
evidence:
  mode: auto
  source_id: local-sight
  endpoint: http://127.0.0.1:7396
  query_timeout_ms: 1000
  query_bytes: 1048576
  max_items: 32
  max_bytes: 262144
```

### Transport and field bounds

- **Endpoint**: Remote origins require HTTPS with standard certificate/hostname checks; HTTP accepts literal loopback addresses only (`loopback_unauthenticated`, ignoring `token_file`). Supply only the origin—no `/api`, userinfo, query, or fragment.
- **HTTPS `token_file`**: Required for HTTPS. Must be a user-owned regular file with no group/other permissions (`<= 4096` bytes, no symlinks). Never pass token contents on the command line.

| Setting | Bounds and behavior |
| --- | --- |
| `mode` | `auto` or `off` (`required` is rejected until capability admission is implemented) |
| `source_id` | 1–128 chars `[A-Za-z0-9._-]` (label only, not process identity) |
| `query_timeout_ms` | `1..60000` ms (automatic startup/observation reads cap at `1000` ms) |
| `query_bytes` | `1..4194304` aggregate response bytes (including compatibility probes) |
| `max_items` | `1..128` projected records (including the native candidate) |
| `max_bytes` | `4096..2097152` bytes for the complete projected context |

## Run and inspect

1. Start the configured target and query status from a second terminal:

```bash
aw run --config ./aw.yaml --agent qoder
aw service status --config ./aw.yaml
```

2. Check `configured_sources` and `observations[].source` in the JSON output:
   - Source states: `unknown`, `ready`, `lost`, `unsupported`, `recovered`.
   - `ready` / `recovered` confirm query transport reachability only; collection and eBPF status stay `unknown` until capability evidence exists.
   - Resident instances detect transport loss/recovery in the background, clearing queued reads on loss while keeping local audit metadata (`runtime.observed`, `runtime.exited`, `coverage.changed`).

3. To inspect coverage gaps and dispatch owners offline, pass saved `SourceCapability` files to `aw plan`:

```bash
aw plan --config ./aw.yaml --agent qoder --source ./native-source.json --source ./sight-source.json
```

### Observation bounds and lifecycle

- **Non-blocking hooks**: When an event has no action steps, AW installs pure observation callbacks that return native no-ops without waiting for background source reads (local metadata still flushes before acknowledgement).
- **Per-instance caps**: 1 worker, 2 queued candidates, 1 retained projection, and at most `256` callbacks per instance (overflow appears in `gaps` while action steps continue). History matches exact native session and the [framework-name contract](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/en/runtime/evidence-context.md#identity-association); concurrent conflicting instances report `source_session_conflict`.
- **Shutdown**: Normal exit, handled signals, or launch failure drains at most 1 running + 2 queued reads within a 5-second launcher deadline while leaving the shared AW daemon and AgentSight running.

## Missing source or eBPF

- In `auto` mode, missing credentials, service, or compatible data report a reason while Agent execution and local audit continue.
- To disable observation, set `evidence.mode: off` (or remove the block) and restart the daemon.
- User-space trajectories work without eBPF when the independent collector supports the Agent (default collector scans every 30 seconds, so immediate GETs can lag). AW never alters completed Hook decisions with late evidence.
- Linux AgentSight can also import AW's public audit export directly; see [AW execution audit](../../../user-guide/en/agentsight/integrations.md#aw-execution-audit).

## Freeze evidence for an active AW event

Embedding clients (not needed for `aw run`) can freeze an active event's original candidate, constraints, and selected evidence (`aw.evidence-context/v1` and `aw.evidence/v1`):

1. Save the active event handle to `operation.json`:

```json
{
  "method": "freeze_context",
  "event_id": "<active event ID>",
  "instance_id": "<owning instance ID>",
  "candidate_revision": "<candidate revision from the event handle>"
}
```

2. Send the request to the daemon socket:

```bash
aw request --socket /absolute/private/state/aw.sock --timeout-ms 5000 < operation.json
```

Rules: plain `open_event` identity cannot select source history; repeated calls reuse the same immutable snapshot; closure, expiry, concurrency, or stale revisions fail explicitly; returned content is unredacted and not stored in the metadata-only journal. Without an `evidence` block, `freeze_context` returns AW-only data with `source_not_configured` (default `32` items / `262144` bytes).
