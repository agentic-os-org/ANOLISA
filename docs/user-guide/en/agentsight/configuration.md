# AgentSight Configuration

[中文版](../../zh/agentsight/configuration.md)

AgentSight reads one JSON file: `/etc/agentsight/config.json` (override with `--config`).
It controls which processes are traced, which features run, and how much memory the pipeline may
use. The reference copy shipped with the source is `src/agentsight/agentsight.json`.

## Two rules to know before you edit

1. **Your file replaces the built-in defaults; it does not extend them.** If your `cmdline.allow`
   list omits a rule, that Agent is no longer discovered. Always start from the shipped file and
   add to it.
2. **Reload instead of restart.** After editing, run `sudo systemctl reload agentsight.service`.
   The supervisor restarts both workers so they re-read the file; tracing resumes within seconds.

## File layout

```json
{
  "schema_version": 7,
  "storage": {
    "base_path": "/var/log/sysak/.agentsight",
    "max_total_size_mb": 2200,
    "primary": { "retention_days": 30, "max_db_size_mb": 500, "check_interval_secs": 60 },
    "genai": { "retention_days": 30, "max_db_size_mb": 200, "check_interval_secs": 60 },
    "interruptions": { "retention_days": 30, "max_db_size_mb": 100, "check_interval_secs": 60 },
    "trajectories": { "retention_days": 30, "max_db_size_mb": 500, "check_interval_secs": 300 },
    "optimization": { "retention_days": 30, "max_db_size_mb": 200, "check_interval_secs": 300 },
    "security_audit": { "retention_days": 30, "max_db_size_mb": 200, "check_interval_secs": 3600 },
    "reuse": { "retention_days": 30, "max_db_size_mb": 200, "check_interval_secs": 300 },
    "causal": { "retention_days": 30, "max_db_size_mb": 200, "check_interval_secs": 300 },
    "enforcement": { "retention_days": 30, "max_db_size_mb": 100, "check_interval_secs": 60 }
  },
  "runtime": {
    "sls_logtail_path": ""
  },
  "server": {
    "auth": { "enabled": true }
  },
  "deadloop": {
    "enabled": false,
    "kill_after_count": 3
  },
  "features": {
    "token_stats": true,
    "tokenizer": { "enabled": false, "cache_size": 4 },
    "session_mapping": { "enabled": true, "max_entries": 10000 },
    "sqlite_storage": { "enabled": true, "batch": { "max_size": 100, "flush_ms": 100 } },
    "resource_sampling": false,
    "auto_file_diagnosis": false,
    "interruption_detection": { "enabled": true },
    "audit": true,
    "token_consumption": false,
    "sls_logtail": false,
    "trajectory_collection": { "enabled": false, "scan_interval_secs": 30 },
    "reuse_llm_judge": false
  },
  "runtime_limits": {
    "event_channel_capacity": 10000,
    "event_channel_policy": "backpressure",
    "event_channel_max_bytes_mb": 64,
    "pending_genai_max_count": 1000,
    "pending_genai_max_bytes_mb": 16,
    "pid_cache_size": 1024,
    "connection_capacity": 128,
    "connection_max_bytes_mb": 64,
    "ffi_channel_max_bytes_mb": 64,
    "max_connection_body_mb": 8,
    "max_sse_retained_mb": 2,
    "retain_raw_sse": false,
    "connection_idle_timeout_secs": 60,
    "connection_hard_timeout_secs": 300,
    "ring_buffer_mb": 64
  },
  "https": [
    { "rule": ["dashscope.aliyuncs.com"] },
    { "rule": ["api.openai.com"] }
  ],
  "http": [],
  "cmdline": {
    "allow": [
      { "rule": ["*cosh-core*"], "agent_name": "CoshNG" },
      { "rule": ["*node*", "*claude*"], "agent_name": "Claude" }
    ],
    "deny": [
      { "rule": ["*", "*", "-c", "*sftp-server*"] }
    ]
  },
  "codex_offsets": { "schema_version": 1, "entries": [] }
}
```

## SQLite storage policies

`storage.base_path` is the directory shared by AgentSight-owned databases.
`storage.max_total_size_mb` limits their combined physical allocation and defaults to `2200` MiB.
Set it to `0` to disable the combined limit; any enabled value must be at least `9` MiB. AgentSight
re-reads valid edits before each maintenance pass and retains the last valid value while the file is
missing, incomplete, or invalid.

In schema v5, every per-store policy uses the same keys: `retention_days`, `max_db_size_mb`, and
`check_interval_secs`. A zero value disables the corresponding age-retention, capacity, or
scheduled-maintenance rule. If `check_interval_secs` is `0`, no automatic pass is scheduled even
when the other two values are non-zero.

| Store | Retention | Size limit | Check interval |
|---|---:|---:|---:|
| `storage.primary` (`agentsight.db`) | 30 days | 500 MiB | 60 seconds |
| `storage.genai` (`genai_events.db`, including evaluations) | 30 days | 200 MiB | 60 seconds |
| `storage.interruptions` | 30 days | 100 MiB | 60 seconds |
| `storage.trajectories` | 30 days | 500 MiB | 300 seconds |
| `storage.optimization` | 30 days | 200 MiB | 300 seconds |
| `storage.security_audit` | 30 days | 200 MiB | 3,600 seconds |
| `storage.reuse` | 30 days | 200 MiB | 300 seconds |
| `storage.causal` | 30 days | 200 MiB | 300 seconds |
| `storage.enforcement` | 30 days | 100 MiB | 60 seconds |

Maintenance first removes expired eligible rows. If that changed the database, a successful WAL
checkpoint gates the capacity phase. Physical allocation above `max_db_size_mb` triggers pruning;
the pass deletes the oldest eligible records until logical usage is at most 90% of the limit. It
does not run `VACUUM`, so freed pages remain on the SQLite freelist for later writes.

`check_interval_inserts` is no longer supported. When `schema_version` is missing or older than the
current version, AgentSight shallow-merges its top-level keys onto the current defaults and
validates the merged document first: if valid, it backs up the file and rewrites it with
`schema_version` set to `7`; if validation fails (for example, because an existing `storage`
section still carries removed nested keys such as `check_interval_inserts`), AgentSight skips
the backup and rewrite (emitting a `log::warn!` when a logger is active) and leaves the
original file untouched so `serve` prints the rejection error naming the rejected setting to
`stderr` and exits non-zero. Start custom files from the shipped `agentsight.json` and
do not copy obsolete keys into the file.

## Feature switches

Everything under `features` can be turned off independently. A disabled feature is not
instantiated at all, so it costs no memory and no I/O.

| Feature | JSON path | Default | Effect |
|---|---|---|---|
| Token accounting | `features.token_stats` | `true` | Core capability: per-Agent, per-model Token counting |
| Local tokenizer | `features.tokenizer.enabled` | `false` | Hugging Face tokenizer fallback when the provider returns no usage block |
| Session mapping | `features.session_mapping.enabled` | `true` | Maps provider response IDs to Agent session IDs |
| SQLite storage | `features.sqlite_storage.enabled` | `true` | Local persistence; off means a no-op store and an empty Dashboard |
| Resource sampling | `features.resource_sampling` | `false` | On Linux and macOS, sample CPU, RSS and write counters every second. Requires SQLite. |
| Automatic hot-file diagnosis | `features.auto_file_diagnosis` | `false` | Inspect files for 15 seconds on disk alerts (Linux write accounting or macOS writable file candidates). With only sampling enabled, use the Dashboard to request a capture. Restart trace after changing either flag. |
| Interruption detection | `features.interruption_detection.enabled` | `true` | Detects failures, stalls, and loops |
| Audit | `features.audit` | `true` | Persists LLM calls and process actions |
| Token consumption records | `features.token_consumption` | `false` | Extra aggregated consumption records |
| External log export | `features.sls_logtail` | `false` | Writes structured events to a log file for an external collector |
| Trajectory collection | `features.trajectory_collection.enabled` | `false` | Periodically scans local Agent JSONL sessions and Hermes `state.db` into `trajectories.db` (trace mode only) |
| Reuse LLM judge | `features.reuse_llm_judge` | `false` | Allows `POST /api/reuse/judge` to ask the configured LLM to label trajectories the rules cannot place; every call is billed |

`reuse_llm_judge` affects only `POST /api/reuse/judge`. Leave it disabled unless you have configured an optimization LLM and explicitly want paid second-level labelling. Reload the service after changing it so the server reads the new setting.

Tuning knobs that come with a feature:

| Setting | Default | Meaning |
|---|---|---|
| `features.tokenizer.cache_size` | `4` | Number of tokenizer models kept in memory |
| `features.session_mapping.max_entries` | `10000` | Bound of the response-ID → session-ID map |
| `features.sqlite_storage.batch.max_size` | `100` | Rows per write batch |
| `features.sqlite_storage.batch.flush_ms` | `100` | Maximum batch delay in milliseconds |
| `features.trajectory_collection.scan_interval_secs` | `30` | Scan interval for discovering JSONL sessions and Hermes SQLite trajectories; storage cleanup uses `storage.trajectories.check_interval_secs` |
| `features.trajectory_collection.scan_dirs` | unset | Overrides default roots and environment paths. Each path may be a session root, Hermes home/database, or a workspace containing `.claude/projects` within four levels |

## Runtime limits

These limits bound retained payloads in the pipeline. Include the process baseline, eBPF ring buffer,
decoder working memory and allocator overhead when choosing a process memory limit.
The packaged systemd unit still uses `MemoryMax=350M`.

| Setting | Default | Meaning |
|---|---|---|
| `cpu_budget_percent` | `25` | Cooperative trace-process CPU target; `0` disables pacing, `100` means one logical CPU |
| `event_channel_capacity` | `10000` | Bounded probe → pipeline channel |
| `event_channel_policy` | `backpressure` | Wait for a queue slot after byte admission; `drop_newest` rejects a full queue. `sample`, `sample:N` and `sample=N` retain every Nth event (default N=10) |
| `event_channel_max_bytes_mb` | `64` | Byte cap for queued probe payloads; `0` disables it. Byte-limit rejection drops the event and increments the channel drop counter, independently of the slot policy |
| `pending_genai_max_count` | `1000` | Shared limit for raw completed captures, session-ID waits and local SQLite retries |
| `pending_genai_max_bytes_mb` | `16` | Byte cap for the same queue |
| `pid_cache_size` | `1024` | PID → Agent name LRU entries |
| `connection_capacity` | `128` | HTTP connection cache entries; must be greater than zero. Set at least as high as the expected concurrent connections |
| `connection_max_bytes_mb` | `64` | Shared HTTP/1 + HTTP/2 retained-byte budget, including buffer capacity and decoder state; `0` disables it |
| `ffi_channel_max_bytes_mb` | `64` | FFI event payload budget through callback completion; `0` disables it. Admission also observes the existing 10000-event queue limit |
| `max_connection_body_mb` | `8` | Per-connection body limit, checked as fragments arrive |
| `max_sse_retained_mb` | `2` | Retained SSE payload per stream, including unfinished events; minimum effective limit is 1 KiB |
| `retain_raw_sse` | `false` | Preserve the original SSE sequence instead of reducing provider deltas; still subject to the byte limits |
| `connection_idle_timeout_secs` | `60` | Soft inactivity timeout: snapshot a pending SQLite row once, while keeping the stream available to resume |
| `connection_hard_timeout_secs` | `300` | Finalize and release inactive HTTP/1 connections and HTTP/2 streams as incomplete; `0` disables this timeout |
| `ring_buffer_mb` | `64` | eBPF ring buffer size; must be a power of two |

The default `connection_capacity=128` accommodates 128 concurrent HTTP/1 connections.
Choose a capacity covering the actual connections used by all Agents; one Agent can open multiple
connections. HTTP/2 allows four times that many stream entries and shares the same byte budget.
HTTP/1 connections and HTTP/2 streams with traffic in the last 5 seconds are skipped by capacity
eviction. If every entry is protected, the new exchange is rejected with
`abandon_reason=capacity_rejected`; existing calls continue. Protection covers request assembly,
response waiting and response streaming. In-flight calls become eligible after
5 seconds. Completed HTTP/1 connections reserve their slot for another 5 seconds for keep-alive
reuse, retaining only the connection identifier and completion time. Reservations count toward
`connection_capacity` and expire without further traffic; new connections may be rejected during
that interval. HTTP/2 stream IDs are not reused, so completed streams do not reserve slots.
Hard byte limits can still reclaim protected entries. Explicit capacities in existing
configs remain unchanged. Restart capture after changing runtime limits.

CPU pacing is enabled by default with `cpu_budget_percent=25`; set it to `0` to disable it.
Pacing runs before completed-capture analysis and writes, sharing
process CPU admission with primary/GenAI maintenance. Raw captures move into a bounded queue,
using at most half the shared pending-byte allowance; a full queue applies backpressure.
Cleanup yields between small operations and resumes on later worker ticks. Lower targets can
increase delivery and cleanup latency. This is a cooperative target rather than a kernel quota:
individual operations and other process threads can exceed it. Check capture completeness,
probe drops, queue growth and response-drain time when tuning it.
`agentsight_completion_queue_count`, `agentsight_completion_queue_bytes` and
`agentsight_completion_wait_seconds` expose delayed delivery; `agentsight_cpu_budget_deferred_total`
records CPU admission deferrals.

When capacity, replacement, a byte limit, hard inactivity, process exit or shutdown ends a call,
AgentSight emits a record with `finish_reason="incomplete"`, `abandon_reason` and `incomplete=true`.
Capacity eviction, capacity rejection and byte-limit removal retain only bounded routing and
correlation metadata with `metadata_only=true`: bodies, messages and token usage are omitted,
and full payload analysis is skipped. Each retained field is capped at 2 KiB, with at most eight
routing/correlation headers. Byte-limit removals also include `truncated=true`. Other lifecycle
removals preserve captured partial evidence. These records use the normal FFI delivery path even
without SQLite; v2 callbacks expose the metadata and typed callbacks expose the incomplete finish reason.
Active traffic refreshes the inactivity timer. Soft snapshots require SQLite and keep the call in memory;
hard maintenance also runs in FFI mode when no capture events arrive.

Semantic-only delivery reduces SSE deltas and releases raw TLS buffers during the stream.
Enable `retain_raw_sse` when an exporter needs the original event sequence. FFI raw HTTPS fallback
also selects the original sequence. Both modes keep the configured resource limits.

Runtime metrics exported through `AGENTSIGHT_METRICS_FILE` include
`agentsight_http_conn_removed_total{reason,state}`, `agentsight_http_abandoned_emitted_total{reason}`,
`agentsight_http_conn_active`, `agentsight_http_conn_retained_bytes`, `agentsight_ffi_inflight_bytes`,
and `agentsight_ffi_dropped_total{reason}`. FFI queue overload drops the newest event and increments
the `count` or `bytes` reason. These counters help distinguish an incomplete capture from a slow consumer.

## Agent discovery rules

`cmdline.allow` decides which processes count as Agents and what name they get. Each rule is a list
of command-line tokens with `*` wildcards; all tokens must match in order.

```json
{ "rule": ["*node*", "*claude*"], "agent_name": "Claude" }
```

matches a process whose first argument contains `node` and whose next argument contains `claude`.

The shipped file covers Hermes, Codex, Runloop, cosh (`Cosh`), cosh-ng (`CoshNG`), OpenClaw,
Claude Code, Qwen Code, AgentScope, and Qoder CLI — 36 rules in total.

Qoder CLI rules cover native/versioned binaries and Node launchers. Its legacy
`*.qoder.sh` gateway is included in `https`. Existing configurations retain their
own `cmdline` and `https` sections during migration; append the Qoder rules from
the shipped file if those sections are customized. Linux tracing requires root
or the documented BPF capabilities. Protocol support covers the encoded HTTP/SSE
chat endpoint; it does not imply support for every Qoder product or transport.

To add your own Agent, append a rule and reload:

```json
{ "rule": ["*python*", "*my_agent*"], "agent_name": "MyAgent" }
```

```bash
sudo systemctl reload agentsight.service
```

Then confirm the rule is live:

```bash
sudo agentsight discover --list-known | grep -i MyAgent   # rule now listed
sudo agentsight discover                                   # run your Agent, then see it matched
```

`discover` reads the same `config.json` the tracer uses, so `--list-known` reflects your addition
(pass `--config <path>` to check a different file). You can also confirm through captured data —
`sudo agentsight summary --last 1` should show non-zero sessions once the Agent runs; check
`journalctl -u agentsight.service` if nothing arrives.

`cmdline.deny` removes matches that would otherwise be traced — the default entry keeps
`sftp-server` subprocesses out of the data.

Two practical points:

- A Rust or Go Agent binary is not matched by `node*`-style rules. Add a rule for the binary name.
- Wrapper processes matter. cosh-ng spawns `cosh-shell` and `cosh-core`, so both have rules.

## Endpoint rules

| Section | Purpose |
|---|---|
| `https` | Domains whose TLS traffic is decrypted through uprobes. Add your provider domain here if it is missing. |
| `http` | Plaintext HTTP targets captured through the TCP probe. |

```json
"https": [
  { "rule": ["dashscope.aliyuncs.com"] },
  { "rule": ["api.openai.com"] },
  { "rule": ["my-gateway.internal"] }
]
```

## Dashboard authentication

```json
"server": { "auth": { "enabled": true } }
```

Token authentication is on by default. Loopback requests skip it; remote requests need the token.
Set `enabled` to `false` only on a trusted internal network — see
[Dashboard guide](dashboard.md#authentication).

## Dead-loop auto-stop

```json
"deadloop": { "enabled": false, "kill_after_count": 3 }
```

Off by default. When enabled, AgentSight terminates an Agent process after it repeats the same
tool-call loop `kill_after_count` times. Detection and reporting of dead loops work regardless;
this switch only controls whether AgentSight acts. See
[Interruption detection](interruption-detection.md#dead-loop-handling).

## External log export

```json
"runtime": { "sls_logtail_path": "" },
"features": { "sls_logtail": false }
```

A non-empty `runtime.sls_logtail_path` activates file-based export of structured events for an
external log collector, and the path can be changed while AgentSight is running. Leave it empty to
keep everything local. See [Data and storage](data-and-storage.md#external-log-export).

## Codex offsets

`codex_offsets` holds per-version symbol offsets for Codex CLI, which statically links its TLS
library and exports no symbols. AgentSight tries the symbol table, then byte-pattern matching, then
this table. If a new Codex release is not captured, regenerate the entry with
`src/agentsight/scripts/extract-codex-offsets.py`.

## schema_version and upgrades

`schema_version` (currently `7`) marks the config format. On start, AgentSight compares it with the
built-in version:

- equal or newer → your file is left untouched;
- missing or older → AgentSight shallow-merges its top-level keys into the current defaults, sets
  the current schema version, and validates the merged document:
  - if valid → copies your file to `config.json.bak.<unix-seconds>` and writes the merged file;
  - if invalid → skips the backup and rewrite (emitting a `log::warn!` when a logger is active)
    and leaves your file untouched so `serve` prints the rejection error naming the rejected
    setting to `stderr` and exits non-zero.

Existing top-level sections are preserved and missing sections are added from the defaults. Nested
values within an existing section are kept as written rather than recursively merged. After an
upgrade, review obsolete nested keys against the shipped `agentsight.json`, then reload the service.

Schema v5 introduces the bounded HTTP and FFI retention defaults described above and lowers the
probe and deferred GenAI byte budgets.

Schema v4 replaces insert-count storage checks with `check_interval_secs` for every policy and adds
`reuse`, `causal`, and `enforcement`. These sections are added by the shallow merge when absent;
existing custom sections remain unchanged.

## Environment variables

| Variable | Purpose |
|---|---|
| `AGENTSIGHT_TOKENIZER_PATH` | Directory holding local tokenizer models |
| `AGENTSIGHT_ENFORCER_SOCKET` | Enforcer socket path (default `/run/agentsight/enforcer.sock`) |
| `AGENTSIGHT_CHROME_TRACE` | Writes a Chrome trace file for pipeline profiling |
| `AGENTSIGHT_METRICS_FILE` | Enables atomic Prometheus runtime snapshots at the given file path; unset or empty disables export |
| `AGENTSIGHT_METRICS_INTERVAL_SECS` | Minimum interval between runtime metrics snapshots in positive whole seconds (default `1`); only used when `AGENTSIGHT_METRICS_FILE` is set |
| `RUST_LOG` | Log level, e.g. `RUST_LOG=debug` |

Runtime metrics are updated no more often than the configured interval. AgentSight
also writes a final snapshot on shutdown, even if the interval has not elapsed.
An invalid interval, including `0`, causes startup to fail when metrics export
is enabled.

## Verify a change

```bash
sudo systemctl reload agentsight.service
systemctl is-active agentsight.service
sudo agentsight summary --last 1
```

Malformed JSON syntax does not stop `trace` or `serve`. AgentSight logs the parse error (and
`serve` also prints the warning to `stderr`), leaves the file unchanged without creating a schema
backup, and uses the embedded defaults; `serve` also disables the optional `tokenless_api`
integration. By contrast, when the config file is valid JSON that fails schema or semantic
validation (such as an out-of-range `storage.max_total_size_mb` or a removed key like
`check_interval_inserts`), or when the config path exists but cannot be read (for example, wrong
permissions or a directory at that path), `serve` exits non-zero (`1`), prints the error naming the
rejected setting or read failure to `stderr`, and stops without falling back to embedded defaults
or creating `.dashboard_token`. Other startup errors, including invalid `tokenless_api` settings,
can still stop the service. Check the file and startup warnings with:

```bash
python3 -m json.tool /etc/agentsight/config.json > /dev/null && echo "JSON ok"
journalctl -u agentsight.service -n 30 --no-pager
```

## Workspace snapshot backend (Linux)

The optional `ws_ckpt` section configures how AgentSight invokes the local
ws-ckpt CLI:

```json
{
  "ws_ckpt": {
    "binary": "/usr/bin/ws-ckpt",
    "restore_enabled": false,
    "plugins": {
      "example-openclaw": {
        "runtime": "openclaw",
        "config_path": "/home/example/.openclaw/ws-ckpt.json"
      },
      "example-hermes": {
        "runtime": "hermes",
        "config_path": "/home/example/.hermes/config.yaml"
      }
    }
  }
}
```

`binary` defaults to `ws-ckpt` on PATH. AgentSight uses the CLI to list snapshots,
view file changes, and request guarded rollback when restore is enabled. The CLI
connects to the daemon and verifies the peer UID.

If the daemon uses a custom socket address, set `socket` to pass that address to
the CLI through its `WS_CKPT_SOCKET` environment variable. AgentSight chooses the
address from `socket`, its own `WS_CKPT_SOCKET` environment variable, or
`/run/ws-ckpt/ws-ckpt.sock`, in that order.

Settings are read per request. Sight shows workspace snapshots only when
`rollback --guarded --json --check` confirms the registered workspace and the
CLI supports `diff --format json`. This also applies in read-only mode. If either
check fails, the snapshot and restore controls are hidden and the ATIF trace
remains available. Omit `plugins` when tool calls carry explicit workspace
arguments. No workspace is inferred from process cwd.

Each `plugins` key must match the recorded ATIF agent name and identify its actual
host instance. `runtime` is `openclaw` (persisted JSON) or `hermes` (YAML section
`plugins.ws-ckpt`). If the Hermes instance sets `HERMES_HOME`, point `config_path`
to that instance's `config.yaml`. An optional `workspace_override` records its known
environment override or host default. Do not substitute the server's HOME or
environment. A config modified after the recorded call is not used to infer that
call's historical workspace; unknown bindings remain unresolved.

For automatic snapshots without a recorded ws-ckpt call, Sight can use the bound
plugin configuration when it sets `autoCheckpoint: true`. The binding and its
configuration file must predate the start of the trajectory. A recorded
workspace operation takes precedence over this fallback.

Snapshot data and restore operations require Dashboard credentials, including on
loopback. The Dashboard can check whether a registered workspace is available
before prompting for a token. Restore also requires `restore_enabled: true` and
is off by default. See
[snapshot APIs](data-and-storage.md#workspace-snapshot-api) for the confirmation
protocol and [Dashboard snapshot controls](dashboard.md#workspace-snapshots-in-execution-steps).

## Tokenless statistics API

For a remote Tokenless instance, add this optional top-level setting to the configuration
passed to `agentsight serve --config /etc/agentsight/config.json`:

```json
{"tokenless_api":{"url":"http://127.0.0.1:7397","credential_file":"/etc/agentsight/tokenless-api-token"}}
```

The credential file holds the same Bearer token configured for `tokenless stats serve`.
Use a private connection or HTTPS proxy. The server reads the file at startup; restart
AgentSight after changing it. Credentials stay on the backend. Invalid `tokenless_api`
settings fail startup; malformed JSON in the shared file follows the fallback above.
Omitting this setting preserves the existing local database integration.
