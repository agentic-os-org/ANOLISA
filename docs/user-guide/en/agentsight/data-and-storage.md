# AgentSight Data and Storage

[中文版](../../zh/agentsight/data-and-storage.md)

Everything AgentSight captures stays on the host in SQLite databases. The Dashboard, the CLI, and
the HTTP API are three views over the same files.

## Where the data lives

All databases sit in `/var/log/sysak/.agentsight/`, created with a private umask so only root can
read them.

| File | Content |
|---|---|
| `genai_events.db` | The main store: LLM calls plus periodic CPU/RSS samples for their Agent processes, with timings, session and conversation IDs |
| `agentsight.db` | Audit records (LLM calls and process actions) and Token consumption aggregates |
| `interruption_events.db` | Detected interruptions with their type, severity, and evidence |
| `optimization.db` | Results of Dashboard optimization analyses |
| `trajectories.db` | ATIF v1.7 trajectories, only when `features.trajectory_collection` is enabled |
| `.agentsight-private/security.db` | Security events, cases, evidence, and containment state |
| `.agentsight-private/enforcement.db` | Enforcement bindings, violations, and transitions |
| `.agentsight-private/reuse.db` | Trajectory reuse labels, human decisions, LLM verdicts, and label audit events |
| `.agentsight-private/causal.db` | Durable causal-attribution cases |
| `.dashboard_token` | The Dashboard access token (64 hex characters, root-only) |
| `optimization_config.json` | LLM settings entered on the Dashboard Settings page (API key stored here) |
| `*.db-wal`, `*.db-shm` | SQLite write-ahead log and shared memory; normal, and checkpointed on clean shutdown |

`--db` on `serve`, `dashboard`, `skill-metrics`, `audit`, `metrics`, `summary`, and `interruption`
points at a different database file, which is how you browse a copy or an archive. The tracer
itself always writes to the default directory.

> `serve --db <path>` resolves every sibling store from the `--db` directory — GenAI events, the
> interruption store, the trajectory store, and the health checker all follow it. The private
> security, enforcement, reuse, and causal stores follow from its `.agentsight-private/`
> subdirectory. So an archived copy is shown in isolation, without mixing in the live host's data.
> Put the sibling `.db` files and, when present, `.agentsight-private/` directory beside the file you
> pass. A bare relative `--db name.db` uses the current directory.

> These files contain full prompts and model responses. Treat them as sensitive: keep the directory
> permissions as installed, and be careful when copying them off the host.

When SQLite is the only active output, completed calls are saved immediately. A registered default
Logtail output whose deployment file is missing or telemetry is disabled does not add a session wait.
If the Agent's session becomes known later, the stored session ID and full-event JSON are updated
together. FFI callbacks and
active external exporters keep the existing session-resolution wait before delivering a call.
Output gates are checked for each call, so enabling or resuming Logtail restores that wait for
subsequent calls.

The optional [AW audit importer](integrations.md#aw-execution-audit) keeps public
execution objects and chain checkpoints in `aw-audit/audit.db`. Its database
file is private to the importing user and capped at 64 MiB, with SQLite WAL
sidecars. At capacity the importer retains existing checkpoints and reports
write failures. The normal retention sweep leaves this projection intact.

## Retention and size limits

`trajectories.db` keeps Hermes scan fingerprints in `source_session_states`, keyed by collected
session ID, source and canonical database path. This metadata survives payload eviction and collector
restarts; unchanged sessions stay evicted until the source changes. The table is created and seeded
from existing Hermes trajectory metadata on writable open, without reading ATIF payloads. Maintenance
removes state when its source-message timestamp expires or its source file disappears. With age
retention disabled, state remains while its source database exists. No JSON config version change
or source Hermes database modification is required.

When an SSE call exceeds a capture byte limit or is evicted for connection capacity, AgentSight
reports bounded metadata with `incomplete=true`, `metadata_only=true` and `abandon_reason`,
without bodies, messages or token usage; byte-limit removal also sets `truncated=true`. Capacity
eviction skips in-flight calls active within the last 5 seconds, including request assembly and
response waiting. If all entries are protected, the new exchange
is rejected with `abandon_reason=capacity_rejected`. Completed HTTP/1 connections keep a payload-free
slot reservation for 5 seconds so their next keep-alive request can reuse it. Active connections
and reservations together stay within `connection_capacity`; new connections may be rejected until
a reservation expires. Hard byte limits can still reclaim active entries. A bounded marker suppresses subsequent tail reads from that call, preventing
repeated incomplete records and further connection evictions. A new request or HTTP response clears
the marker, except a capacity-rejected exchange stays suppressed until a new request arrives.
Markers can be displaced by capacity and expire during maintenance after the larger of
the configured connection soft timeout, hard timeout, and 60 seconds. Hard-timeout removal still
allows a late response to resume as response-only evidence.

Schema v4 gives every AgentSight-owned database a `retention_days`, `max_db_size_mb`, and
`check_interval_secs` policy:

| Store | Default policy | Cleanup coverage | Configuration |
|---|---|---|---|
| `agentsight.db` | 30 days, 500 MiB, every 60 seconds | Full: audit, Token, HTTP, and consumption history | `storage.primary` |
| `genai_events.db` | 30 days, 200 MiB, every 60 seconds | Full: GenAI events, resource samples, and evaluation runs share this physical target | `storage.genai` |
| `interruption_events.db` | 30 days, 100 MiB, every 60 seconds | Full interruption history | `storage.interruptions` |
| `trajectories.db` | 30 days, 500 MiB, every 300 seconds | Partial: trajectory payloads are pruned while recent file and Hermes session fingerprints remain protected | `storage.trajectories` |
| `optimization.db` | 30 days, 200 MiB, every 300 seconds | Full optimization-result history | `storage.optimization` |
| `.agentsight-private/security.db` | 30 days, 200 MiB, every 3,600 seconds | Partial: terminal graphs and unreferenced events are pruned; active case graphs remain protected | `storage.security_audit` |
| `.agentsight-private/reuse.db` | 30 days, 200 MiB, every 300 seconds | Partial: old label events and unconfirmed, purely automatic labels only | `storage.reuse` |
| `.agentsight-private/causal.db` | 30 days, 200 MiB, every 300 seconds | Partial: oldest cache entries are evicted, but the latest entry is retained | `storage.causal` |
| `.agentsight-private/enforcement.db` | 30 days, 100 MiB, every 60 seconds | Partial: violations and terminal transitions only | `storage.enforcement` |

Tokenless's `stats.db` is listed by the status API as external. AgentSight opens it read-only and
never applies its lifecycle policy; Tokenless remains responsible for that file.

`storage.max_total_size_mb` adds a combined physical-allocation limit across the nine managed
AgentSight databases. It defaults to `2200` MiB, accepts `0` to disable the combined limit, and
otherwise must be at least `9` MiB so every database can retain the minimum enforceable allocation.

A zero value disables its corresponding rule: age cleanup, size cleanup, or scheduled checks. An
interval of zero therefore disables automatic governance for that store even if its age and size
values are non-zero. The old `check_interval_inserts` key is unsupported. On startup, older
configurations are shallow-merged onto the current defaults, updated to the current
`schema_version`, and validated before any write: valid merged documents are backed up to
`config.json.bak.<unix-seconds>` and rewritten, whereas configurations still carrying a removed
key such as `check_interval_inserts` fail validation, skip the backup and rewrite (emitting a
`log::warn!` when a logger is active), and leave the original file untouched so `serve` prints
the rejection error naming the rejected setting to `stderr` and exits non-zero.

Each existing long-running `trace`, `serve`, local trace, or local serve process starts at most one
lightweight `sqlite-maintenance` thread; no separate maintenance process is launched. That thread
runs all of its database jobs sequentially. When `trace` and `serve` both cover one physical file,
they coordinate through `<db>.maintenance.lock`; the process that acquires the lock performs fresh
retention and size measurements before acting.

GenAI maintenance uses a separate connection from capture delivery and queries. Deletion releases
the write lock between small batches, and a busy database defers maintenance to the next pass.
WAL checkpointing copies frames in passive mode before attempting immediate truncation, so a pinned
reader does not make maintenance wait while excluding the capture writer.
Maintenance yields before starting another delete batch while capture writes or queued retries
need the writer, and resumes on a later scheduled pass.

When periodic maintenance is enabled, the trace process delegates primary and GenAI WAL checkpoints
to that worker instead of triggering them on capture commits. With `runtime_limits.cpu_budget_percent=0`,
passive checkpoints run about once a second between retention/capacity checks. With a nonzero CPU budget,
the worker polls every 20 ms and requests a passive checkpoint after 1 MiB of WAL growth or 50 ms since
the previous checkpoint, including while a cleanup pass is yielding between bounded operations.
`check_interval_secs` still controls cleanup. A capacity pass attempts WAL truncation only at its boundary,
after the live-page target is reached or no eligible rows remain. SQLite's synchronous durability setting
is unchanged. Disabling periodic maintenance retains automatic WAL checkpointing on capture connections.

With `runtime_limits.cpu_budget_percent` enabled, primary and GenAI cleanup yield between bounded
operations and continue on later worker ticks. They share CPU admission with capture delivery;
retention and capacity targets remain in effect, but a cleanup pass may take longer to finish.

Completed captures that encounter a transient SQLite write lock stay in the existing pending
queue for retry. They share `pending_genai_max_count` and `pending_genai_max_bytes_mb` with
session-ID waits. Retries do not resend records to external sinks. Budget rejection and permanent
write failures are logged; `agentsight_genai_sqlite_retry_total` records queued, busy, stored,
over-budget and failed outcomes.

Every pass follows the same lifecycle:

1. Delete records older than the retention cutoff, subject to the store's schema-safe eligibility rules.
2. If age deletion changed the database, require a successful WAL checkpoint before continuing.
3. Trigger capacity pruning only when physical allocation (database, WAL, and SHM) exceeds the limit.
4. Delete the oldest eligible records and checkpoint between rounds until logical usage reaches 90% of the limit.

The 90% target counts live pages only, so WAL and SHM are not included; physical usage can exceed
`max_db_size_mb` by roughly their size until the boundary checkpoint truncates the WAL.

The combined-budget ranking also includes WAL and SHM. A WAL-heavy database can therefore rank first
for one pass; its maintenance checkpoints before pruning, and subsequent passes rebalance using the
new physical allocation.

Automatic maintenance never runs `VACUUM`. Freed pages remain on the freelist and are reused by
future writes, so a large physical file can be healthy when its logical usage is within target. To
return disk space to the filesystem, stop the service and run
`sudo sqlite3 /var/log/sysak/.agentsight/<db> 'VACUUM;'` manually during a maintenance window.

The partial stores deliberately preserve durable decisions and control state. Reuse maintenance
never deletes human-owned, confirmed, or overridden labels. Enforcement maintenance preserves
bindings, pending or indeterminate transitions, and credential intent/snapshot state. Causal entries
are caches, so eviction can cause a later request to repeat a billed attribution computation.

> For container deployments: retention only matters when the data directory is
> persistent. Without a volume mount, every container restart wipes all data —
> see [Containers and sidecars](deployment.md#containers-and-sidecars).

The Settings page changes the combined limit through `POST /api/storage/config`. Long-running
`trace`, `serve`, local trace, and local serve processes started with a configuration file re-read
valid edits before maintenance, so no restart is required. Local processes started without
`--config` cannot persist edits. A missing, incomplete, or invalid file leaves the last valid limit
active. The page also shows physical and logical usage, cleanup coverage, and maintenance-worker
state.

Check current usage from the API:

```bash
TOKEN=$(sudo cat /var/log/sysak/.agentsight/.dashboard_token)
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:7396/api/storage/status \
  | python3 -m json.tool
```

The response uses schema version `3`. Each store reports availability, size, policy, coverage, and
`size_state`, plus a `maintenance` object with `scheduled`, `worker_running`,
`worker_heartbeat_unix_ms`, `last_attempt_unix_ms`, `last_success_unix_ms`, `last_result`,
`consecutive_failures`, and `next_run_unix_ms`. Trajectories, security audit, reuse, causal, and
enforcement report `partial` coverage for their protected data. Runtime fields describe only the
process serving this response, so an unscheduled trace-owned store does not prove that another trace
process is stopped. No database path is returned. Treat `within_policy` only as a capacity result:
worker health comes from the scheduling, heartbeat, attempt, result, and failure fields.

You can also inspect the directory directly:

```bash
sudo du -sh /var/log/sysak/.agentsight
sudo ls -la /var/log/sysak/.agentsight
```

## Clearing data

```bash
sudo systemctl stop agentsight.service
sudo rm -rf /var/log/sysak/.agentsight
sudo systemctl start agentsight.service
```

Removing the directory also removes the Dashboard token, so a new one is generated on the next
start. To keep the history instead, copy the directory somewhere safe and browse it later with
`agentsight serve --db /path/to/genai_events.db`.

## Resource anomalies

On Linux and macOS, enable `features.resource_sampling` and `features.sqlite_storage.enabled` in the
[configuration](configuration.md) and restart trace. Linux uses the usual eBPF privileges. macOS samples accessible processes using native resource counters.
Sampling defaults to off. Verify that Agent auto-discovery covers the writer. For Antigravity CLI,
add `{"rule":["agy"],"agent_name":"Antigravity"}` or `{"rule":["*/agy"],"agent_name":"Antigravity"}`
to your existing `cmdline.allow` according to the first argument. Keep the other rules. Check the
actual service process separately for desktop deployments. Disable sampling and restart to stop.

The detector reads each process every second. After the initial discovery point, ordinary CPU, RSS and write rates are stored as sample means for each UTC minute. `sample_count` and `window_start_ms` identify each summary in the trend API; missing write counters leave its rate null. A transition or manual capture commits the preceding 30 seconds and the event immediately, then retains individual points for 30 seconds. Overlapping windows share points. A sampling gap, exit or clean shutdown seals partial minutes. A forced stop can lose the in-memory lead-in and incomplete minute. Existing history remains readable.

On macOS, a 15-second file capture inspects writable regular-file descriptors for the selected process. During capture, AgentSight checks for newly opened descriptors every few milliseconds and backs off when inspecting a busy descriptor table takes longer. This polling ends with the capture. The Dashboard lists candidate paths and observed modification-time changes. Other writers may change the same file, and a file opened and closed between snapshots may be missed. Linux uses VFS probes for per-file successful write counts and bytes.

`GET /api/metrics/resource-anomalies` returns `observations` newest first, including background
activity after the last model call. Optional filters are inclusive Unix nanoseconds `start_ns` and
`end_ns` (default last 24 hours), positive `pid`, exact `agent_name` and `limit` (1–500, default 100).
Each observation stores the timestamp, PID, process start ticks, Agent name and an `events` array
in the GenAI resource history. The same retention policy applies.

The [Resource alerts page](dashboard.md#resource-alerts) reads `GET /api/metrics/resource-trend`
with the observation's `pid` and `process_start_ticks` and an inclusive `start_ns` to `end_ns`
range of up to ten minutes. Its `points` contain Unix milliseconds (`time_ms`), `cpu_percent`
and bytes written per second (`write_bps`). A null rate indicates missing coverage.

| Event | Trigger |
| --- | --- |
| `sustained_disk_write` | At least 1 MiB/s averaged over each of three consecutive 10-second windows |
| `disk_write_budget` | At least 1 GiB within the past hour, evaluated at completed window boundaries |
| `sustained_cpu` | At least 95% of one CPU core across each of three consecutive 10-second windows |

The sampler records `triggered` once and `recovered` when a completed window falls below the
threshold. Process exit, lost counter access and sampling gaps can end coverage without recovery.
Write events include changes in Linux process counters for storage writes (`write_bytes`),
cancelled writeback, logical bytes and write calls. These may include reaped children. A build
can legitimately cross a threshold. The counters cannot establish SSD wear.

With `features.auto_file_diagnosis` enabled, when either disk rule triggers, refresh the same query after about 15 seconds. The original
observation's `file_diagnosis.status` starts as `pending`. On Linux, inspect `file_diagnosis.top_files`
for up to ten regular files ranked by successful logical write bytes (`written_bytes`).
Each row identifies a device and inode, the first observed `basename` (up to 95 bytes) and a
`path_suffix` with up to four parent directories (63 bytes each, within the filesystem).
Treat the suffix as a hint. Names can be sensitive and share the resource history's retention.
Compare `empty_starts` with `write_calls`. Frequent writes at offset zero to an empty file
suggest repeated truncation. Confirm with [check-writes](cli-reference.md#agentsight-check-writes).

For a manual capture, choose a recent process from `GET /api/metrics/resource-targets`.
Send an authenticated JSON `POST /api/metrics/file-diagnosis` with its `pid` and `process_start_ticks`.
A 202 response contains a string `request_id`. Match it to a `manual_file_diagnosis` event in the observations.
A 409 indicates stale samples, a duplicate or a cooldown. Unclaimed requests expire after ten seconds.

Manual requests and opted-in disk alerts load these temporary eBPF probes. They filter by process, aggregate in
kernel memory and collect no file contents. The 15-second window covers subsequent
`vfs_write` and, when available, `vfs_writev` calls. Even a `complete` result can be empty
if writes stopped, came from children or bypassed those hooks (for example, memory mappings).
`partial` indicates missing vector coverage or recorded drops (`map_drops`). Each window tracks
up to 256 file identities and 256 concurrent threads. Two jobs may run at once (`busy` for excess).
Triggers within 60 seconds for the same process report `cooldown` and the earlier `trigger_ns`.
`unavailable` can indicate missing privileges, unsupported hooks or process exit. Collector
shutdown can return `cancelled`.

The VFS hooks are system-wide. During diagnosis, other processes that write frequently
can also use more CPU, even though only the selected process contributes to the file totals.
AgentSight prefers `fentry`/`fexit` to reduce this cost. If those hooks are unavailable for
vector writes, it tries `kprobe`/`kretprobe` for vector writes alone. If the scalar hooks
are unavailable, it tries the same fallback for both paths.

## HTTP API

The server publishes its own route inventory, so you never have to guess:

```bash
curl -s http://127.0.0.1:7396/api/docs | python3 -m json.tool
```

Requests from anywhere other than loopback need the token:

```bash
TOKEN=$(sudo cat /var/log/sysak/.agentsight/.dashboard_token)
curl -s -H "Authorization: Bearer $TOKEN" http://<host>:7396/api/sessions
```

Endpoint groups in 0.11:

| Group | Examples | Purpose |
|---|---|---|
| Service | `GET /health`, `GET /metrics`, `GET /api/docs` | Liveness, Prometheus metrics, route list (`/health` and `/metrics` are loopback-only) |
| Authentication | `GET /api/auth/status`, `GET /api/auth/verify`, `POST /api/auth/login` | Auth state, capability list, token → cookie exchange |
| Sessions and traces | `GET /api/sessions`, `GET /api/sessions/{id}/traces`, `GET /api/sessions/{id}/resources`, `GET /api/traces/{id}`, `GET /api/conversations/{id}`, `POST /api/sessions/search` | Session list, per-session conversation summaries (keyed by `conversation_id`) and process resources, per-call detail by response id, semantic search |
| Metrics | `GET /api/timeseries`, `GET /api/metrics/latency`, `GET /api/metrics/cache`, `GET /api/agent-names` | Token time series, latency percentiles, prompt-cache hit rate and low-hit causes (same fields as `agentsight cache --json`), Agent filter values |
| Interruptions | `GET /api/interruptions`, `/count`, `/stats`, `/session-counts`, `/conversation-counts`, `POST /api/interruptions/{id}/resolve` | Triage and resolution |
| Agent health | `GET /api/agent-health`, `DELETE /api/agent-health/{pid}`, `POST /api/agent-health/{pid}/restart` | Live Agent state and recovery actions |
| Tokenless records | `POST /api/tokenless/refresh`, `GET /api/tokenless/records`, `GET /api/tokenless/records/{cache_id}` | Refresh saved statistics, list metadata, and read details; content requires explicit `include_content=true`. All three routes require Dashboard credentials, including on loopback |
| Token savings | `GET /api/token-savings`, `GET /api/token-savings/session/{id}` | Tokenless savings |
| ATIF export | `GET /api/export/atif/session/{id}` (also `trace` and `conversation`) | Trajectory export |
| Workspace snapshots | `GET /api/ws-ckpt/{kind}/{id}/snapshots`, `POST /api/ws-ckpt/diff`, `POST /api/ws-ckpt/restore/{prepare,execute,result}` | Local ws-ckpt queries and explicit guarded file restore; credentials required, including loopback |
| Trajectories | `GET /api/trajectories`, `/filters`, `/steps`, `/{session_id}` | Collected trajectories. The list accepts optional `label`, `exclude_label`, and `human_backed` filters; `label` is comma-separated effective labels such as `good,bad` |
| Reuse labels | `POST /api/reuse/triage`, `GET /api/reuse/sessions`, `POST /api/reuse/sessions/{session_id}/label`, `POST /api/reuse/sessions/labels:batch-confirm`, `GET /api/reuse/label-stats`, `POST /api/reuse/judge` | Rule triage and human label decisions. The judge requires `features.reuse_llm_judge=true` and configured LLM credentials; it makes billed model calls |
| Preferences | `GET /api/preferences`, `/export`, `/turns` | User preference analysis, Markdown export, and source user turns for agent-side reasoning |
| Storage | `GET /api/storage/status`, `POST /api/storage/config` | Schema-v3 combined limit, capacity, coverage, and maintenance-worker status; POST persists the combined limit when a config file is available |
| Skill metrics | `GET /api/skill-metrics`, `/downloads`, `/loads`, `/usage-ratio`, `/distribution`, `/hotness` | Skill adoption |
| Optimization | `POST /api/optimize/sessions/{id}/{dimension}`, `GET /api/optimize/results`, `GET` and `POST /api/optimize/config` | LLM-assisted analysis |
| Quality and attribution | `POST /api/grader/evaluate`, `GET /api/grader/latest`, `POST /api/causal-attribution` | Session quality scoring, root-cause attribution |
| Security and audit | `GET /api/security/*`, `GET /api/audit/*`, `POST /api/audit/cases/{id}/review` | Present when agent-sec-core is installed |
| Enforcement | `GET /api/enforcement/health`, `POST /api/enforcement/bindings`, `GET /api/enforcement/violations` | Present when the enforcer is installed; mutations always require the token |

Time ranges are nanosecond epochs (`start_ns`, `end_ns`), matching the CLI's `--last` window.

```bash
# last hour of sessions
NOW=$(date +%s%N); AGO=$((NOW - 3600000000000))
curl -s "http://127.0.0.1:7396/api/sessions?start_ns=$AGO&end_ns=$NOW" | python3 -m json.tool | head
```

Fetch the raw CPU/RSS points and activity intervals for one Session:

```bash
curl -s "http://127.0.0.1:7396/api/sessions/<SESSION_ID>/resources?max_points=2000" | python3 -m json.tool
```

Each sample is process-level and contains an epoch-nanosecond timestamp, PID, CPU percentage, and
resident memory in bytes. For a multi-process Agent, the Dashboard sums the PIDs associated with
the Session. This is execution-context data rather than strict per-Session attribution: a shared
Agent process can serve more than one Session at the same time. LLM intervals use captured request
and response timestamps; a Tool Call interval is inferred from the LLM response that requested the
tool to the next LLM request carrying the matching tool result. Gaps not covered by an LLM call or
a matched Tool Call are returned as `idle`; unmatched Tool Calls are not assigned a fabricated end
timestamp.

## Process output in Chrome traces

For an aggregated process lifecycle, Chrome Trace output retains the beginning of stdout and
stderr, at most 64 KiB per stream. Once a stream reaches that limit, its later output is omitted;
the other stream can continue up to its own limit. If the limit cuts through a UTF-8 character,
the incomplete tail is omitted. Other invalid bytes use lossy text decoding.

## Prometheus metrics

```bash
curl -s http://127.0.0.1:7396/metrics | head
```

```
# HELP agentsight_token_input_total Total input tokens consumed by agent (all-time)
# TYPE agentsight_token_input_total counter
agentsight_token_input_total{agent="CoshNG"} 100000
agentsight_token_input_total{agent="Cosh"} 50000
```

Counters are per Agent and all-time: `agentsight_token_input_total`,
`agentsight_token_output_total`, `agentsight_token_total_total`, `agentsight_llm_requests_total`.
`/metrics` is loopback-only, so scrape it with a node-local Prometheus agent or expose it through a
local reverse proxy. `agentsight metrics` prints the same content from the CLI.

`agentsight_http_sse_discarded_bytes_total{reason}` counts tail bytes skipped while an abandoned SSE
marker is retained. Compare it with `agentsight_http_conn_removed_total{reason,state}` to distinguish
resource pressure from normal completion. Aggregator stage timings include compact SSE reads.
`agentsight_http2_closed_stream_discarded_bytes_total` counts DATA payload bytes skipped after
HTTP/2 completion or resource/protocol abandonment; trailers still update the header decoder.

## Trajectory export (ATIF v1.7)

Any session, conversation, or single trace exports as a self-contained JSON trajectory — Agent
metadata, steps, messages, tool calls, and Token totals:

```bash
curl -s http://127.0.0.1:7396/api/export/atif/session/<SESSION_ID> > session.atif.json
```

The Dashboard's Trajectory Viewer offers the same file through **Download JSON**, and can re-import
one captured on another host. Use it for offline analysis, sharing a reproduction, or feeding
evaluation pipelines.

## External log export

AgentSight can write structured events to a file for an external log collector to pick up:

```json
{
  "runtime": { "sls_logtail_path": "/var/log/anolisa/agentsight/events.jsonl" },
  "features": { "sls_logtail": true }
}
```

The path can be changed while AgentSight runs — set it to `""` to pause export. Leave both settings
at their defaults if you want the data to stay entirely local. Collector-side configuration
(endpoints, credentials) is out of scope for AgentSight.

## Backup

```bash
sudo systemctl stop agentsight.service
sudo tar czf agentsight-data-$(date +%F).tar.gz -C /var/log/sysak .agentsight
sudo systemctl start agentsight.service
```

Stopping the service first ensures the WAL is checkpointed, so the archive is consistent.

## Workspace snapshot API

These Linux-only routes use local ws-ckpt storage and create no additional
snapshot database. Reading snapshot data and restoring files require Dashboard
credentials even on loopback.

- `HEAD /api/ws-ckpt/{kind}/{id}/snapshots`: for `session` and `conversation`,
  the Dashboard can check whether to prompt for a token. Returns an empty
  `204` for a registered workspace that passes the ws-ckpt compatibility checks,
  or `404` when unavailable. Normal trajectory
  access rules apply, including read access on loopback.
- `GET /api/ws-ckpt/{kind}/{id}/snapshots`: `kind` is `session`, `conversation`,
  or `trajectory` (collected ATIF). Session queries prefer captured events, then
  collected ATIF. A confirmed successful ws-ckpt operation selects the workspace;
  omitted parameters use only an explicitly bound plugin configuration. The
  response includes `trajectory`, `scope`, `step_snapshots`, `unassigned`,
  `association` and `completeness`. An unresolved workspace returns `scope: null`.
  If a compatibility check fails, the response keeps `trajectory`, sets
  `scope: null` and `restore_enabled: false`, and returns an empty `step_snapshots`.
  Pass `completeness.next_cursor` as `cursor` to continue; all pages retain the
  same Step boundaries and `as_of` cutoff. A cursor for a changed snapshot page
  returns `409` and requires a reload. An unsupported `kind` or malformed
  `cursor` returns `400`. A missing trajectory returns `404`.
  Snapshots before the first Step or at/after the cutoff appear only in
  `unassigned` diagnostics, never as a Step action.
- `POST /api/ws-ckpt/diff`: body `{"workspace":"<WS_ID>","snapshot_id":"<FULL_ID>"}`.
  Returns existing file-level `changes`, authoritative `scope`, the snapshot ID
  and comparison time. For read-only requests, Sight checks the full ID in the
  snapshot list before running the CLI diff. When rollback is enabled, Sight
  uses the guarded CLI preview and includes its `generation` and `diff_digest`
  in `restore_preview`. No line-by-line contents are returned.
- `POST /api/ws-ckpt/restore/prepare`: body contains the same `target`,
  `writers_stopped: true` and `expected_preview` copied from `restore_preview`.
  The operator must ensure there are no concurrent writes during rollback.
  Sight obtains a fresh guarded preview of the same target and compares its
  generation and diff digest with the values from the displayed preview. Both
  must match before it returns a sealed `confirmation_token` and operation ID.
  A mismatch returns `409` and requires a fresh preview.
- `POST /api/ws-ckpt/restore/execute`: body `{"confirmation_token":"<TOKEN>"}`.
  The daemon locks the workspace, verifies the exact target, generation, and diff,
  then applies the rollback without creating a protection snapshot. Returns
  `status: "succeeded"` or `"unknown"`. A refusal with `effect: "known_no_effect"`
  lets the operator refresh and prepare a new confirmation if they choose to retry.
  Keep the original token and query the result endpoint when the outcome is
  uncertain, including when the CLI times out before returning a complete result.
- `POST /api/ws-ckpt/restore/result`: accepts the same token and returns durable
  `evidence` recorded by the daemon. This lookup remains available when the
  snapshot compatibility checks fail. Missing evidence does not establish
  that restore had no effect.

Snapshots use `[Agent Step start, next Agent Step start)`, with the last interval
ending at `as_of`. Association does not prove who created the snapshot; automatic
hooks, independent CLI and other sessions' snapshots in that workspace are also
included. Configure restore separately as described in
[configuration](configuration.md#workspace-snapshot-backend-linux).

## Related pages

- [CLI reference](cli-reference.md) — query the same data from the shell
- [Dashboard guide](dashboard.md) — the UI over these databases
- [Configuration](configuration.md) — storage and retention switches

Queried Tokenless statistics are saved in `genai_events.db` alongside the existing GenAI
store. Repeating a query replaces metadata for the same endpoint, source ID and original
timestamp, preserving explicitly fetched content. Original source session IDs are retained.
These copies follow `storage.genai` age and capacity cleanup; they do not modify Tokenless's database.
