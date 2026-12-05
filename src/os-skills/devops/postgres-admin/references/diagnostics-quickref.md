# PostgreSQL Diagnostics Quick Reference (PG 13–17)

Read-only commands ordered global -> session -> storage/replication. Always
prefix `psql` invocations with read-only enforcement and non-interactive flags:

```bash
export PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=10000"
export PGCONNECT_TIMEOUT=5
# Run as: psql -X -v ON_ERROR_STOP=1 -P pager=off -c "<SQL>"
```

## Server Identity and Privileges

| Command / Query | Purpose |
|-----------------|---------|
| `pg_isready -t 5` | Fast connection readiness without opening a SQL session (`0`=accepting, `1`=rejecting, `2`=no response) |
| `systemctl is-active -- postgresql` | Local service state on systemd hosts (degrades cleanly inside containers) |
| `SELECT version(), current_setting('server_version_num')::int, pg_is_in_recovery(), now() - pg_postmaster_start_time() AS uptime;` | Version gate (13–16 vs 17), primary/replica role, and uptime |
| `SELECT pg_has_role(current_user,'pg_monitor','MEMBER'), pg_has_role(current_user,'pg_read_all_stats','MEMBER');` | Verify whether full `pg_stat_activity` queries and settings are visible |
| `scripts/pg-inspect.sh summary --json` | Structured read-only snapshot across service, connections, locks, and replication |

## Connections and Sessions

| Query | Purpose |
|-------|---------|
| `SELECT count(*) AS client_conns, current_setting('max_connections')::int AS cap FROM pg_stat_activity WHERE backend_type = 'client backend';` | Client connections vs `max_connections` cap (excludes background processes) |
| `SELECT coalesce(state,'background') AS state, count(*) FROM pg_stat_activity GROUP BY 1 ORDER BY 2 DESC;` | Connection breakdown by state (`active`, `idle`, `idle in transaction`) |
| `SELECT usename, datname, count(*) FROM pg_stat_activity GROUP BY 1,2 ORDER BY 3 DESC LIMIT 15;` | Top users and databases holding connection slots |
| `SELECT pid, usename, datname, extract(epoch FROM now()-query_start)::int AS sec, left(query,120) FROM pg_stat_activity WHERE state='active' AND pid<>pg_backend_pid() ORDER BY query_start ASC LIMIT 20;` | Longest active queries, oldest first |
| `SELECT pid, usename, datname, application_name, extract(epoch FROM now()-xact_start)::int AS xact_sec FROM pg_stat_activity WHERE state LIKE 'idle in transaction%' ORDER BY xact_start ASC LIMIT 20;` | Stale `idle in transaction` sessions pinning MVCC snapshots and locks |

## Locks and Transactions

| Query | Purpose |
|-------|---------|
| `SELECT a.pid, a.usename, pg_blocking_pids(a.pid) AS blockers, left(a.query,120) FROM pg_stat_activity a WHERE cardinality(pg_blocking_pids(a.pid))>0 ORDER BY a.query_start ASC LIMIT 20;` | Authoritative waiter -> blocker chain |
| `SELECT mode, granted, count(*) FROM pg_locks GROUP BY 1,2 ORDER BY 2 ASC, 3 DESC LIMIT 20;` | Lock pressure summary (ungranted waiters first) |
| `SELECT pid, usename, datname, state, xact_start, extract(epoch FROM now()-xact_start)::int AS xact_sec FROM pg_stat_activity WHERE xact_start IS NOT NULL ORDER BY xact_start ASC LIMIT 15;` | Oldest open transactions (also checks vacuum horizon blockers) |

## WAL, Replication, and Archiving

| Query | Purpose |
|-------|---------|
| `SELECT application_name, client_addr, state, sync_state, pg_wal_lsn_diff(sent_lsn,replay_lsn) AS replay_lag_bytes, replay_lag FROM pg_stat_replication ORDER BY replay_lag_bytes DESC NULLS LAST LIMIT 20;` | Primary-side streaming replica lag and sync state |
| `SELECT status, sender_host, sender_port, slot_name, flushed_lsn, last_msg_receipt_time FROM pg_stat_wal_receiver;` | Replica-side receiver health (omits `conninfo` to avoid printing credentials) |
| `SELECT slot_name, slot_type, active, wal_status, restart_lsn FROM pg_replication_slots ORDER BY active ASC, slot_name LIMIT 20;` | Detect inactive or `lost`/`unreserved` slots pinning `pg_wal` |
| `SELECT archived_count, failed_count, last_archived_wal, last_failed_wal, last_failed_time FROM pg_stat_archiver;` | WAL archive backlog or failure check for PITR |

## Checkpoints, Autovacuum, Bloat, and Wraparound

| Query | Purpose |
|-------|---------|
| PG 13–16: `SELECT checkpoints_timed, checkpoints_req, checkpoint_write_time, checkpoint_sync_time, buffers_checkpoint, buffers_backend FROM pg_stat_bgwriter;` | Checkpoint frequency and backend-write pressure on PG 13–16 |
| PG 17+: `SELECT num_timed, num_requested, write_time, sync_time, buffers_written FROM pg_stat_checkpointer;` | Checkpoint metrics moved to `pg_stat_checkpointer` in PG 17 |
| `SELECT schemaname, relname, n_live_tup, n_dead_tup, last_autovacuum, last_autoanalyze FROM pg_stat_user_tables ORDER BY n_dead_tup DESC LIMIT 20;` | Top tables by dead tuples and autovacuum recency |
| `SELECT datname, age(datfrozenxid) AS xid_age, pg_size_pretty(pg_database_size(datname)) AS size FROM pg_database ORDER BY xid_age DESC LIMIT 20;` | XID wraparound headroom (`>1e9` urgent) and database sizes |
| `SELECT schemaname, relname, pg_size_pretty(pg_total_relation_size(relid)) AS total_size FROM pg_stat_user_tables ORDER BY pg_total_relation_size(relid) DESC LIMIT 15;` | Largest user tables including indexes and TOAST |

## Configuration and Reload Inspection

| Command / Query | Purpose |
|-----------------|---------|
| `scripts/pg-inspect.sh config-check --conf /path/to/postgresql.conf` | Offline static validation, duplicate check, durability red-line audit, include warning |
| `SELECT sourcefile, sourceline, name, CASE WHEN name IN ('ssl_passphrase_command', 'primary_conninfo') THEN '<redacted>' ELSE setting END AS setting, applied, error FROM pg_file_settings WHERE error IS NOT NULL LIMIT 30;` | Detect hard config errors before/after `pg_reload_conf()` (`error IS NULL AND NOT applied` indicates non-fatal overrides or pending restart) |
| `SELECT name, CASE WHEN name IN ('ssl_passphrase_command', 'primary_conninfo') THEN '<redacted>' ELSE setting END AS setting, unit, context, pending_restart FROM pg_settings WHERE pending_restart LIMIT 50;` | Parameters edited on disk that still require a restart (`context = 'postmaster'`) |

## Gated Exceptions (Not Read-Only)

| Statement | Gate |
|-----------|------|
| `EXPLAIN (BUFFERS) <select>;` | Safe read-only plan inspection (does not execute) |
| `EXPLAIN (ANALYZE, BUFFERS) <select>;` | Executes the full query with no implicit `LIMIT`: plain `SELECT` only with user confirmation; refuse outright on writes or `FOR UPDATE` |
