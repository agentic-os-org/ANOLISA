# Redis diagnostics quick reference

Read-only commands, ordered global → object → detail. Safe on a
production instance as written, with two caveats: `--bigkeys` /
`--memkeys` traverse the whole keyspace (see Memory and keyspace), and
`MEMORY USAGE ... SAMPLES 0` is exact but O(N) on the event loop. Use raw
output for simple replies and JSON for the Sentinel lists below. Bound
large output and never open an interactive shell or run `MONITOR`.

## Server identity and state

| Command | Purpose |
|---------|---------|
| `redis-cli --version` | Client version (7.x client matches 7.x server semantics) |
| `redis-cli --raw PING` | Liveness + auth probe; `NOAUTH` means ask the user, not guess |
| `redis-cli --raw INFO server \| grep -E 'redis_version\|redis_mode\|os:\|uptime_in_seconds'` | Version, mode (standalone/cluster/sentinel), uptime (stats observation window) |
| `redis-cli --raw INFO clients \| grep -E 'connected_clients\|blocked_clients\|maxclients'` | Client watermark and blocked count |
| `redis-cli --raw DBSIZE` | Key count of the selected DB (integer, O(1)) |
| `systemctl is-active redis redis-server valkey` | Liveness when redis-cli itself is the problem |

## Clients and connections

| Command | Purpose |
|---------|---------|
| `redis-cli --raw CLIENT LIST TYPE normal \| head -40` | Current client connections (6.2+ server-side filter excludes replica/pubsub; `head` is the bound on older servers) |
| `redis-cli --raw CLIENT LIST \| grep -c 'cmd='` | Connection count cross-check |
| `redis-cli --raw CLIENT LIST \| awk` idle filter (see SKILL.md) | Idle-heavy connections (>300s) |
| `redis-cli --raw INFO stats \| grep -E 'rejected_connections\|total_connections_received'` | Connection pressure and rejects since start |
| `redis-cli --raw INFO clients \| grep blocked_clients` | Blocked (BLPOP/XREAD/WAIT) client count |

## Latency and slow commands

| Command | Purpose |
|---------|---------|
| `redis-cli --raw CONFIG GET slowlog-log-slower-than slowlog-max-len` | Threshold in microseconds (negative = off, 0 = log every eligible command) and capacity in entries |
| `redis-cli --raw SLOWLOG GET 10` | Last 10 slow commands with full argument vectors |
| `redis-cli --raw SLOWLOG LEN` | Entry count (`SLOWLOG RESET` clears evidence - it is a write, confirm first, see checklist) |
| `CONFIG RESETSTAT` (not runnable as listed - write, see checklist) | Zeroes the `INFO stats`/`commandstats` counters - gated the same way as `SLOWLOG RESET`: capture current values first, then only on explicit confirmation |
| `redis-cli --raw CONFIG GET latency-monitor-threshold` | Whether latency events are being recorded (0 = off) |
| `redis-cli --raw LATENCY LATEST` | Latest spike per event |
| `redis-cli --raw LATENCY HISTORY <event>` | Time series of one event (e.g. `event-loop`, `fork`, `expire`) |
| `redis-cli --raw INFO commandstats \| head -30` | Aggregate per-command cost - works even when the slowlog is off |
| `redis-cli --raw INFO stats \| grep latest_fork_usec` | Fork cost - the classic periodic-latency source |

## Memory and keyspace

| Command | Purpose |
|---------|---------|
| `redis-cli --raw INFO memory \| grep -E 'used_memory_human\|used_memory_rss_human\|maxmemory_human\|maxmemory_policy\|mem_fragmentation_ratio'` | The memory picture in one line-set |
| `redis-cli --raw INFO stats \| grep -E 'evicted_keys\|expired_keys\|keyspace_hits\|keyspace_misses'` | Eviction/expiration pressure and cache hit rate |
| `redis-cli --raw INFO keyspace` | Keys per DB with TTL counts (small output) |
| `redis-cli --bigkeys -i 0.1 \| tail -20` | SCAN-based sampler, biggest key per type - full keyspace traversal; minutes on large DBs, so throttle with `-i 0.1` (sleeps 0.1 s per 100 SCAN calls) and keep only the summary |
| `redis-cli --memkeys -i 0.1 \| tail -20` | Memory-focused sampler - full traversal plus one `MEMORY USAGE` per key; throttle it the same way |
| `redis-cli --raw SCAN <cursor> COUNT 1000` | Manual keyspace iteration - bound the loop (e.g. ~50 batches / ~30s), then report partial coverage and ask before continuing |
| `redis-cli --raw MEMORY USAGE <key>` | Per-key memory with default sampling (~5 elements per collection value) - cheap; `SAMPLES 0` is exact but O(N) on the event loop, single identified keys only |
| `redis-cli --raw MEMORY STATS \| head -30` | Allocator-level memory breakdown |
| `redis-cli --raw TYPE <key>` then `SCARD`/`HLEN`/`LLEN`/`XLEN` | Cardinality without materializing contents |

## Persistence

| Command | Purpose |
|---------|---------|
| `redis-cli --raw INFO persistence` | Check `rdb_last_bgsave_status` for snapshots and `aof_last_bgrewrite_status` for rewrites. Read `aof_last_write_status` separately for active AOF writes |
| `redis-cli --raw CONFIG GET save stop-writes-on-bgsave-error` | A failed background save can block writes when `save` is non-empty and the guard is enabled |
| `redis-cli --raw INFO persistence \| grep -E 'aof_current_size\|aof_base_size\|aof_delayed_fsync'` | AOF growth vs last-rewrite baseline and cumulative delayed fsync count |
| `redis-cli --raw INFO stats \| grep -E 'latest_fork_usec\|total_forks'` | Fork cost and frequency |
| `redis-cli --raw CONFIG GET dir dbfilename appendfilename appenddirname appendfsync` | Persistence file locations from the server, not a guessed path |
| `dir="$(python3 <skill-dir>/scripts/redis_persistence_dir.py --for-df)" && df -h "$dir"` | Free space on the persistence filesystem; the helper prints an absolute dir for a local connection and exits non-zero with a specific diagnostic for a relative dir (2), auth failure (3), CONFIG denied/unknown (4), CLI/connection/reply validation failure (5), a remote host (6 - run `df -h` there), a usage error (64), or a failed stdout write (1, reported as `error: cannot write persistence directory: ...`) |
| `redis-cli --raw CONFIG GET logfile` | Server log location for error follow-up |
| `redis-cli --raw LASTSAVE` | Epoch of the last successful RDB save |

## Replication and Sentinel (read-only)

| Command | Purpose |
|---------|---------|
| `redis-cli --raw INFO replication` | Role, connected replicas with offset/lag (on primary) or master link status (on replica) |
| `redis-cli --raw INFO replication \| grep -E '^role\|master_link_status\|master_last_io_seconds_ago\|master_link_down_since_seconds\|master_sync_in_progress'` | Replica link and sync state. When down, use a nonnegative `master_link_down_since_seconds` for duration. Last I/O can stay at `-1`. |
| `reply=$(redis-cli -p 26379 -2 -e --json SENTINEL masters) && python3 scripts/redis_sentinel.py <<<"$reply"` | Up to 20 monitored masters, flagged rows first |
| `reply=$(redis-cli -p 26379 -2 -e --json SENTINEL replicas "$master") && python3 scripts/redis_sentinel.py <<<"$reply"` | Up to 20 replicas of the selected master, flagged rows first |
| `reply=$(redis-cli -p 26379 -2 -e --json SENTINEL get-master-addr-by-name "$master") && python3 scripts/redis_sentinel.py --master-addr <<<"$reply"` | Host and port on separate lines. An unknown master name fails the check |

Run the [Sentinel checks](../SKILL.md#replication-health-read-only) from
the `redis-admin` directory in Bash with Python 3 and redis-cli 7.x. Set
`master` to the monitored name. Report any omitted rows or command failure.

## Config and ACL awareness (report, do not change)

| Command | Purpose |
|---------|---------|
| `redis-cli --raw CONFIG GET maxmemory maxmemory-policy` | Memory cap and eviction semantics |
| `redis-cli --raw CONFIG GET appendonly appendfsync auto-aof-rewrite-percentage` | Durability posture |
| `redis-cli --raw CONFIG GET save` | RDB snapshot schedule |
| `redis-cli --raw CONFIG GET replicaof replica-read-only` | Static replication config (INFO replication shows live state) |
| `redis-cli --raw ACL WHOAMI` | Current user (7.x) |
| `redis-cli --raw ACL GETUSER <current-user>` | Rules of the current user, to explain a `NOPERM` - mask `passwords`/`#<hash>` fields before reporting; never paste full `ACL LIST` output (it echoes unsalted SHA-256 password hashes, which are offline-crackable if the transcript leaks) |

All `CONFIG SET`, `CONFIG RESETSTAT`, `CLIENT KILL`, `SLOWLOG RESET`,
and persistence-triggering commands are writes - see
`references/persistence-safety-checklist.md` before any of them.
