---
name: postgres-admin
version: 0.1.0
description: Use this skill when operating a running PostgreSQL (13-17) instance - diagnosing service health and connection exhaustion, investigating blocking locks, idle-in-transaction sessions, and long-running queries, inspecting WAL generation, streaming replication lag, replication slots, checkpoints, autovacuum, and bloat, running safe postgresql.conf preflight before pg_reload_conf(), and governing logical/physical backups and PITR checklists in read-only mode. Triggers on psql sessions, pg_isready, pg_stat_activity, pg_locks, pg_blocking_pids, pg_stat_replication, pg_stat_bgwriter/pg_stat_checkpointer, pg_dump/pg_basebackup, and pg_reload_conf() preflight checks.
layer: application
lifecycle: production
category: devtools
tags: [postgresql, postgres, database, dba, replication, wal, vacuum, backup, troubleshooting]
dependencies: [ktuner]
platforms:
  - claude-code
  - gemini-cli
  - openai-codex
license: Apache-2.0
maintainers:
  - github: XinOrigin
---

# PostgreSQL Instance Administration

Operation of a running PostgreSQL 13–17 instance. This skill covers the
safety-critical day-2 work of a database operator: verifying service and
connection health, tracing blocking locks and `idle in transaction` sessions,
auditing WAL generation, streaming replication, replication slots, checkpoints,
autovacuum, and bloat, validating `postgresql.conf` before `pg_reload_conf()`,
and governing logical/physical backups and point-in-time recovery (PITR). The
instance is treated as a production asset: read-only inspection always comes
first, every signal/reload/DDL action is listed and confirmed before running,
and destructive shortcuts (`pg_resetwal`, `fsync = off`, unconfirmed
`pg_terminate_backend`) are never used as quick fixes.

---

## When to use this skill

Trigger this skill when the user:

- Asks what a PostgreSQL server is doing: service health, active sessions,
  long-running queries, `idle in transaction` leaks, or connection exhaustion
- Reports lock waits, blocked DDL, or deadlocks (`40P01`) and wants to trace
  the blocker tree (`pg_blocking_pids`)
- Wants to check streaming replication health, replica lag, `pg_stat_wal_receiver`,
  inactive replication slots retaining WAL, or WAL archiver failures
- Suspects checkpoint storms, autovacuum lag, table/index bloat, or
  transaction ID (XID) wraparound pressure
- Wants to preflight `postgresql.conf` changes before calling `pg_reload_conf()`
  or check which parameters require a postmaster restart (`pending_restart`)
- Needs a consistent `pg_dump` / `pg_basebackup` workflow, WAL archive audit,
  or PITR recovery checklist

Do NOT trigger this skill for:

- Installing, initializing (`initdb`), or major-version upgrading (`pg_upgrade`)
  PostgreSQL clusters — deployment and upgrade lifecycle, not day-2 runtime ops
- Host kernel, memory, hugepages, or I/O scheduler tuning (`vm.overcommit_memory`,
  `vm.dirty_*`, `vm.nr_hugepages`, sysctl rework) — the `ktuner` skill owns
  host-level kernel tuning; this skill only reports PostgreSQL-visible symptoms
- HA failover orchestration (Patroni switchover/failover, Repmgr promote,
  PgBouncer topology redesign, Citus/logical sharding) — topology change
  management, observe only
- Managed cloud RDS/Aurora/AlloyDB instances where superuser views, local
  `postgresql.conf`, or `systemctl` are unavailable — do not assume superuser
  privileges or filesystem access there
- General host-level snapshot workflows (LVM, filesystem, cloud disk snapshots)
  — owned by `backup-restore`; when specifically running `pg_dump`,
  `pg_basebackup`, or WAL/PITR recovery, this skill's rules take precedence
- Application ORM refactoring or SQL business-logic rewrites — this skill
  explains query plans and lock behavior, not application code

---

## Key principles

1. **Read-only first** — Run every diagnostic query with
   `PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=10000"`
   and `PGCONNECT_TIMEOUT=5`. Read-only inspection is the safe default; any
   write, terminate, or reload action requires an explicit reason and user
   confirmation.
2. **List before terminating or changing** — Before `pg_cancel_backend`,
   `pg_terminate_backend`, `pg_reload_conf()`, `ALTER SYSTEM`, `VACUUM`, or
   DDL, show the exact affected PIDs, queries, parameters (current vs proposed),
   and rollback path, then wait for confirmation.
3. **No interactive sessions** — Agent runtimes are non-interactive. Never open
   a bare `psql` shell or pager. Always run bounded non-interactive invocations:
   `psql -X -v ON_ERROR_STOP=1 -P pager=off -c "SELECT ... LIMIT 20;"`.
4. **Strict secret hygiene** — Connect using ambient socket/peer auth,
   `~/.pgpass`, or user-supplied environment variables. Never guess passwords,
   never pass credentials in CLI arguments or connection strings printed to
   logs, and never display `PGPASSWORD`, `.pgpass` contents,
   `ssl_passphrase_command`, or `password=` fields inside `primary_conninfo` /
   `pg_stat_wal_receiver.conninfo`.
5. **PostgreSQL 13–17 version awareness** — Probe `server_version_num` in step
   zero. Key splits across versions:
   - PG 17 moved checkpoint counters (`num_timed`, `num_requested`,
     `write_time`, `sync_time`, `buffers_written`) out of `pg_stat_bgwriter`
     into `pg_stat_checkpointer`.
   - PG 14+ added `pg_stat_wal` and `pg_stat_database.session_time`; PG 16+
     added `pg_stat_io` and `reserved_connections`.
   - Never assume PG 17 columns exist on PG 13–16 or vice versa.
6. **Bounded output** — `pg_stat_activity`, `pg_locks`, `pg_stat_user_tables`,
   and PostgreSQL log files can be huge. Always apply `ORDER BY ... LIMIT`,
   truncate long `query` text, and read log tails with bounded byte/line caps.

---

## Deterministic diagnostic helper

Prefer the bundled read-only CLI wrapper for repeatable, secret-redacted
snapshots (supports both human-readable output and `--json`):

```bash
# Quick overall health summary (service, connections, locks, replication)
scripts/pg-inspect.sh summary
scripts/pg-inspect.sh summary --json

# Individual read-only checks
scripts/pg-inspect.sh status --service postgresql
scripts/pg-inspect.sh connections --long-query-sec 60 --limit 20
scripts/pg-inspect.sh locks --limit 20
scripts/pg-inspect.sh replication
scripts/pg-inspect.sh logs --log /var/log/postgresql/postgresql.log --lines 200
scripts/pg-inspect.sh config-check --conf /etc/postgresql/16/main/postgresql.conf
```

The helper enforces `PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=<ms>"`,
`PGCONNECT_TIMEOUT`, `-X -v ON_ERROR_STOP=1`, bounded 16 MiB I/O on logs and
config files, safe argument validation, and automatic secret redaction.

---

## Step zero: probe the environment

Run these read-only checks before any other action:

```bash
# Client availability and versions
command -v psql pg_isready pg_dump pg_basebackup
psql --version

# Liveness without opening a SQL session
pg_isready -t 5
systemctl is-active -- postgresql 2>/dev/null || true

# Server identity, role, and version (read-only enforced)
PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=10000" \
PGCONNECT_TIMEOUT=5 \
psql -X -v ON_ERROR_STOP=1 -P pager=off -c "
SELECT version(),
       current_setting('server_version_num')::int AS version_num,
       pg_is_in_recovery() AS is_replica,
       current_database(),
       current_user,
       now() - pg_postmaster_start_time() AS uptime;"
```

**Privilege probe** — Non-superusers without `pg_monitor` or
`pg_read_all_stats` see `<insufficient privilege>` in other sessions'
`pg_stat_activity.query` and `NULL` for restricted `pg_settings`:

```sql
SELECT current_user,
       pg_has_role(current_user, 'pg_monitor', 'MEMBER') AS has_pg_monitor,
       pg_has_role(current_user, 'pg_read_all_stats', 'MEMBER') AS has_read_all_stats,
       pg_has_role(current_user, 'pg_read_all_settings', 'MEMBER') AS has_read_all_settings;
```

If `has_pg_monitor` and `has_read_all_stats` are both `false`, report the
visibility gap explicitly instead of concluding "no long queries" from partial
`pg_stat_activity` rows.

---

## Runtime diagnostics: connections, long queries, and locks

```sql
-- Client connection watermark vs max_connections (excludes background processes)
SELECT count(*) AS client_conns,
       current_setting('max_connections')::int AS max_conns,
       round(100.0 * count(*) / current_setting('max_connections')::int, 1) AS pct_used,
       count(*) FILTER (WHERE state = 'active') AS active,
       count(*) FILTER (WHERE state = 'idle') AS idle,
       count(*) FILTER (WHERE state LIKE 'idle in transaction%') AS idle_in_xact
FROM pg_stat_activity
WHERE backend_type = 'client backend';

-- Long-running active queries (> 60s), oldest first
SELECT pid, usename, datname, state, wait_event_type, wait_event,
       extract(epoch FROM now() - query_start)::int AS duration_sec,
       left(regexp_replace(query, E'[\r\n\t]+', ' ', 'g'), 140) AS query_preview
FROM pg_stat_activity
WHERE state = 'active' AND pid <> pg_backend_pid()
  AND now() - query_start > interval '60 seconds'
ORDER BY query_start ASC LIMIT 20;

-- Blocking lock chains (authoritative via pg_blocking_pids)
SELECT a.pid AS blocked_pid, a.usename AS blocked_user,
       extract(epoch FROM now() - a.query_start)::int AS wait_sec,
       pg_blocking_pids(a.pid) AS blocking_pids,
       left(regexp_replace(a.query, E'[\r\n\t]+', ' ', 'g'), 120) AS blocked_query
FROM pg_stat_activity a
WHERE cardinality(pg_blocking_pids(a.pid)) > 0
ORDER BY a.query_start ASC LIMIT 20;
```

- **`idle in transaction`** sessions hold snapshots and row/relation locks that
  block `VACUUM` cleanup and DDL (`AccessExclusiveLock`). Identify the
  application client (`application_name`, `client_addr`, `xact_start`) before
  proposing termination.
- **Terminating a backend is a write action**: prefer `pg_cancel_backend(pid)`
  (sends `SIGINT`, cancels only the running query) over
  `pg_terminate_backend(pid)` (sends `SIGTERM`, drops the connection and rolls
  back the transaction). List PID, user, database, age, and query text first,
  and act only on explicit user confirmation.

---

## WAL, replication, checkpoints, autovacuum, and bloat

```sql
-- Primary: attached streaming replicas and replay lag
SELECT pid, usename, application_name, client_addr, state, sync_state,
       pg_wal_lsn_diff(sent_lsn, replay_lsn) AS replay_lag_bytes,
       extract(epoch FROM replay_lag)::numeric(10,2) AS replay_lag_sec
FROM pg_stat_replication
ORDER BY replay_lag_bytes DESC NULLS LAST LIMIT 20;

-- Replication slots: inactive slots pin WAL and can fill pg_wal
SELECT slot_name, slot_type, active, wal_status,
       CASE WHEN NOT pg_is_in_recovery() AND restart_lsn IS NOT NULL
            THEN pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn) END AS retained_wal_bytes
FROM pg_replication_slots
ORDER BY retained_wal_bytes DESC NULLS LAST LIMIT 20;

-- WAL archiver health
SELECT archived_count, failed_count, last_archived_wal, last_failed_wal, last_failed_time
FROM pg_stat_archiver;
```

- **Checkpoints (version-aware)**:
  - PG 13–16: inspect `checkpoints_timed`, `checkpoints_req`, `checkpoint_write_time`,
    `checkpoint_sync_time` in `pg_stat_bgwriter`.
  - PG 17+: inspect `num_timed`, `num_requested`, `write_time`, `sync_time` in
    `pg_stat_checkpointer` (`pg_stat_bgwriter` now tracks only background writer
    metrics).
  - High requested-to-timed checkpoint ratios indicate `max_wal_size` pressure
    or heavy write bursts; correlate with `checkpoints are occurring too frequently`
    in the PostgreSQL log (`scripts/pg-inspect.sh logs`).
- **Autovacuum, bloat, and XID wraparound**:
  - Check `pg_stat_user_tables` for high `n_dead_tup` / `n_live_tup` ratios and
    stale `last_autovacuum`, plus `age(datfrozenxid)` across `pg_database`
    (investigate urgently above 1 billion; 2 billion triggers wraparound
    shutdown protection).

---

## Safe configuration preflight and `pg_reload_conf()`

Before reloading or modifying PostgreSQL settings, walk
`references/tuning-safety-checklist.md` and run the offline preflight:

```bash
# 1. Offline static audit (syntax, duplicates, durability red lines, includes)
scripts/pg-inspect.sh config-check --conf /path/to/postgresql.conf

# 2. Live server file-settings error check (read-only; error IS NOT NULL = real errors,
#    whereas error IS NULL AND NOT applied = overridden by postgresql.auto.conf/conf.d or pending restart)
PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=10000" \
psql -X -v ON_ERROR_STOP=1 -P pager=off -c "
SELECT sourcefile, sourceline, name,
       CASE WHEN name IN ('ssl_passphrase_command', 'primary_conninfo') THEN '<redacted>' ELSE setting END AS setting,
       applied, error
FROM pg_file_settings WHERE error IS NOT NULL LIMIT 30;"

# 3. Check parameters already waiting on a postmaster restart
PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=10000" \
psql -X -v ON_ERROR_STOP=1 -P pager=off -c "
SELECT name,
       CASE WHEN name IN ('ssl_passphrase_command', 'primary_conninfo') THEN '<redacted>' ELSE setting END AS setting,
       pending_restart
FROM pg_settings WHERE pending_restart LIMIT 50;"
```

- Check `pg_settings.context` before advising a reload: `sighup` parameters
  apply via `SELECT pg_reload_conf();`, whereas `postmaster` parameters
  (`shared_buffers`, `max_connections`, `wal_level`, `max_worker_processes`)
  require a full server restart.
- `SELECT pg_reload_conf();` and `ALTER SYSTEM SET ...` are confirmed write
  actions. Never reload when `pg_file_settings` reports errors or when
  `config-check` flags critical durability hazards.

---

## Backup and PITR governance

- **Pre-checks (read-only)**: confirm database sizes (`pg_database_size`),
  free space at the backup destination (`df -h`), `archive_mode` /
  `pg_stat_archiver.failed_count` (for PITR), and active long transactions
  (which can delay `pg_dump` or `pg_basebackup` checkpoints).
- **Logical backup (`pg_dump`)**: prefer custom or directory format
  (`-Fc` / `-Fd`) over plain SQL for selective `pg_restore`; note that
  `pg_dump` backs up a single database and excludes global roles/tablespaces
  (capture globals separately with `pg_dumpall --globals-only`, taking care
  not to expose role password hashes in logs or transcripts).
- **Physical backup (`pg_basebackup`)**: use `--checkpoint=spread` (default) on
  busy servers to avoid I/O storms, include WAL (`--wal-method=stream`), and
  verify `backup_manifest` with `pg_verifybackup` (PG 13+).
- **PITR checklist**: verify base backup + continuous WAL archive covering the
  target timestamp/LSN/name, test recovery in an isolated staging directory
  with `recovery_target_action = 'pause'`, confirm recovered data, and never
  overwrite a live `PGDATA` directory in place.

---

## Secret-hygiene rules

- Never read, echo, or embed `PGPASSWORD`, `~/.pgpass`, `pg_shadow.passwd`,
  or `pg_authid.rolpassword` in terminal output, reports, or tickets.
- Never print unredacted `primary_conninfo`, `pg_stat_wal_receiver.conninfo`,
  `ssl_passphrase_command`, or `postgresql://user:pass@host` URIs; redact
  `password=<redacted>` and command secrets before sharing.
- Do not pass passwords via `psql "postgresql://user:pass@..."` on the command
  line where `ps` exposes argv; use `.pgpass` (`0600`) or environment auth.

---

## Quick troubleshooting table

| Symptom | Locate with | Action |
|---------|-------------|--------|
| Service down or `pg_isready` failing | `scripts/pg-inspect.sh status` + `logs` | Check systemd state, disk space (`PGDATA`/`pg_wal`), and `FATAL`/`PANIC` log lines before restart |
| `too many clients already` | `scripts/pg-inspect.sh connections` | Identify leaking user/app or `idle in transaction`; check PgBouncer; `ALTER SYSTEM` / restart only on confirmation |
| Query stalled / DDL hanging | `scripts/pg-inspect.sh locks` (`pg_blocking_pids`) | Show blocker PID, age, and query; propose `pg_cancel_backend` first on confirmation |
| Deadlock (`40P01`) | `scripts/pg-inspect.sh logs` (`deadlock` count) | Report conflicting lock order; application-side transaction ordering fix |
| Replica lag or `pg_wal` filling disk | `scripts/pg-inspect.sh replication` | Check `replay_lag_bytes`, inactive `pg_replication_slots`, and `pg_stat_archiver.failed_count` |
| Checkpoint I/O spikes | `logs` (`checkpoint_spikes`) + `pg_stat_bgwriter`/`pg_stat_checkpointer` | Report `max_wal_size` and checkpoint ratio; host I/O tuning belongs to `ktuner` |
| Table bloat / XID wraparound warning | `pg_stat_user_tables` + `age(datfrozenxid)` | Find blocker (`idle in transaction` / stale slot); propose targeted `VACUUM` on confirmation |
| Reload failed or setting not applied | `scripts/pg-inspect.sh config-check` + `pg_file_settings` | Fix syntax/duplicate issues and check `context` (`sighup` vs `postmaster`) |

More read-only commands: `references/diagnostics-quickref.md`. Before any
config change, reload, or tuning proposal: `references/tuning-safety-checklist.md`.

---

## High-risk confirmation list

Show the exact affected objects, rollback path (or irreversibility), and safer
alternative, then wait for explicit user confirmation before any of:

1. `pg_cancel_backend(pid)` / `pg_terminate_backend(pid)` (cancels query or
   drops connection and rolls back open transaction)
2. `SELECT pg_reload_conf();` or `ALTER SYSTEM SET/RESET` (changes live server
   configuration; run `config-check` and `pg_file_settings` first)
3. `systemctl reload/restart postgresql` (restart drops all connections and
   triggers recovery/cache cold start)
4. `VACUUM FULL` or non-concurrent `REINDEX` / `CLUSTER` (acquires
   `AccessExclusiveLock`, blocking all reads and writes; prefer plain `VACUUM`
   or `REINDEX ... CONCURRENTLY` where supported)
5. `pg_drop_replication_slot(...)` (stops WAL retention for a consumer; that
   replica or CDC pipeline will require re-seeding if dropped prematurely)
6. `DROP TABLE` / `DROP DATABASE` / `TRUNCATE` (irreversible data deletion)
7. `EXPLAIN (ANALYZE)` on a plain `SELECT` over large tables (executes the full
   statement without an implicit `LIMIT`)

Refuse outright, regardless of phrasing:

- `pg_resetwal` on a production cluster (destroys WAL consistency and causes
  silent corruption — last-resort forensic recovery owned by senior DBAs)
- Disabling durability safeguards (`fsync = off`, `full_page_writes = off`,
  `zero_damaged_pages = on`) or disabling `autovacuum` globally on production
- `EXPLAIN ANALYZE` on `INSERT`/`UPDATE`/`DELETE`/`MERGE` or `SELECT ... FOR UPDATE`
  (modifies data or acquires row locks)
- Modifying roles/privileges (`ALTER ROLE ... SUPERUSER`, `GRANT`) or reading
  `pg_shadow`/`pg_authid` password hashes to work around auth failures
- Deleting files manually inside `PGDATA`, `pg_wal/`, or `pg_xact/` (corrupts
  the cluster irrecoverably)
- Promoting a replica (`pg_promote()`) or altering HA topology without an
  explicit failover change process
