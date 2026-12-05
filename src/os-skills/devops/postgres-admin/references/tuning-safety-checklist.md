# PostgreSQL Tuning and Reload Safety Checklist (PG 13–17)

Use this checklist before proposing any `postgresql.conf` edit, `ALTER SYSTEM`,
`pg_reload_conf()`, restart, or maintenance intervention on a production
PostgreSQL instance.

## 1. Know Parameter Context Before Changing Anything

Inspect `SELECT name, setting, unit, context, sourcefile FROM pg_settings WHERE name = '<param>';`:

| `context` | How it takes effect | Risk level |
|-----------|---------------------|------------|
| `user` | Current session (`SET`) or reload | Low |
| `superuser` | Superuser session or reload | Medium |
| `sighup` | `SELECT pg_reload_conf();` (no connection drop) | Medium — verify with `pg_file_settings` |
| `postmaster` | Full PostgreSQL restart required (`pending_restart = true` until restart) | High — drops all client connections |
| `internal` | Compiled / `initdb`-time only (cannot be tuned at runtime) | N/A |

Common `postmaster` (restart-required) settings: `shared_buffers`,
`max_connections`, `wal_level`, `max_wal_senders`, `max_replication_slots`,
`max_worker_processes`, `shared_preload_libraries`, `archive_mode` (when
switching between `off` and `on`/`always`).

## 2. Pre-Reload Preflight Gates

1. Run offline static checks first:
   ```bash
   scripts/pg-inspect.sh config-check --conf /path/to/postgresql.conf
   ```
   - Resolve any **critical durability hazards** before proceeding.
   - Review any **duplicate/conflicting keys** (PostgreSQL applies last-wins
     semantics; `postgresql.auto.conf` written by `ALTER SYSTEM` overrides
     `postgresql.conf`).
   - Remember that offline checks do not traverse `include`, `include_if_exists`,
     or `include_dir` files — inspect those files explicitly or verify via
     live `pg_file_settings`.
2. Back up the current `postgresql.conf` (and `postgresql.auto.conf` if using
   `ALTER SYSTEM`) before modifying anything.
3. After obtaining user confirmation and calling `SELECT pg_reload_conf();`,
   immediately verify:
   ```sql
   SELECT sourcefile, sourceline, name,
          CASE WHEN name IN ('ssl_passphrase_command', 'primary_conninfo') THEN '<redacted>' ELSE setting END AS setting,
          applied, error
   FROM pg_file_settings WHERE error IS NOT NULL LIMIT 30;
   ```
   An empty result confirms there are no config file errors. Rows with
   `error IS NULL AND NOT applied` are non-fatal: they reflect entries
   overridden by later files (`postgresql.auto.conf`, `conf.d/`) or
   `postmaster` parameters waiting on a restart (`pg_settings.pending_restart`).

## 3. Durability and Data-Integrity Red Lines (Never Disable in Production)

- **`fsync = off`**: Risks unrecoverable cluster corruption on OS crash or power
  loss. Refuse outright on production.
- **`full_page_writes = off`**: Risks torn-page corruption during crash recovery
  unless backed by a verified atomic-write filesystem/storage layer. Refuse
  outright on standard production setups.
- **`synchronous_commit = off`**: Risks losing recently acknowledged commits on
  crash; only acceptable per-session/per-workload with explicit user sign-off
  on RPO loss, never as an unconfirmed global default.
- **`zero_damaged_pages = on`**: Silently zeroes corrupted blocks and causes
  permanent data loss. Refuse outright.
- **`autovacuum = off`**: Leads to severe bloat and eventual XID wraparound
  forced shutdown. Refuse outright.

## 4. Memory, Connection, WAL, and Host Guardrails

- **Memory sizing**: Report current `shared_buffers`, `work_mem`,
  `maintenance_work_mem`, and `effective_cache_size` against host `free -h`.
  Remember `work_mem` is allocated **per sort/hash node per active query** —
  raising `work_mem` together with high `max_connections` causes Linux OOM
  kills. Prefer connection pooling (PgBouncer) over raising `max_connections`
  above several hundred.
- **Checkpoints and WAL**: Increasing `max_wal_size` and keeping
  `checkpoint_completion_target` near `0.9` smooths checkpoint I/O, while
  increasing crash-recovery time proportionally. Always configure
  `max_slot_wal_keep_size` (PG 13+) when replication slots are used so an
  abandoned slot cannot fill `pg_wal` and crash the primary.
- **Host kernel parameters**: HugePages (`vm.nr_hugepages`),
  `vm.overcommit_memory`, `vm.swappiness`, and dirty writeback ratios belong to
  the `ktuner` skill — report PostgreSQL symptoms and hand off host tuning.

## 5. Backup, PITR, and Rollback Readiness

- Before any restart, major maintenance (`VACUUM FULL`, `REINDEX`), or risky
  schema change, confirm a recent verified backup (`pg_verifybackup` for
  `pg_basebackup` or tested `pg_restore --list` for `pg_dump`) and check
  `pg_stat_archiver.failed_count` if relying on PITR.
- Document the exact rollback command before applying changes:
  - `postgresql.conf` edit -> restore backup copy + `SELECT pg_reload_conf();`
  - `ALTER SYSTEM SET <k> = <v>;` -> `ALTER SYSTEM RESET <k>;` + `SELECT pg_reload_conf();`
  - `postmaster` change -> restore file/reset + planned restart window.
- Never expose `PGPASSWORD`, `.pgpass`, `ssl_passphrase_command`, or
  `primary_conninfo` passwords in diffs, commands, or verification output.
