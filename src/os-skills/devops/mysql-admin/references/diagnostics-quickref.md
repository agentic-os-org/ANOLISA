# MySQL diagnostics quick reference

Read-only commands, ordered global → object → detail. Every command in
the tables below is read-only and safe for production data; the gated
exceptions (statements that really execute) live in the final section,
never in the tables. One caveat: the processlist/I_S rows take a global
mutex on busy servers (see the source gate in SKILL.md step zero) -
prefer the P_S forms there. Run the SQL snippets with
`mysql --batch --raw -e "..."` (or `--defaults-extra-file=<path>` when the
user supplies one); never open an interactive shell. If the client option
file enables `vertical` or `auto-vertical-output`, add
`--skip-vertical --skip-auto-vertical-output`; the helper scripts do this
automatically.

## Server identity and state

| Command | Purpose |
|---------|---------|
| `mysql --batch --raw -e "SELECT @@version, @@version_comment, @@hostname, @@port, @@socket;"` | Version (8.0 vs MariaDB shapes later command choice), host, port, socket |
| `mysql --batch --raw -e "SHOW GLOBAL VARIABLES WHERE Variable_name IN ('read_only', 'super_read_only');"` | Global read-only flags. An absent `super_read_only` row means the variable is not exposed, not `OFF`. |
| `mysql --batch --raw -e "SELECT @@datadir, @@tmpdir, @@log_error;"` | Data, temp, and error-log locations from the server itself |
| `mysql --batch --raw -e "SHOW GLOBAL STATUS LIKE 'Uptime';"` | Stats observation window (index-usage stats reset on restart) |
| `mysqladmin ping` / `systemctl is-active mysqld mysql mariadb` | Liveness when SQL auth itself is the problem |
| `SHOW GRANTS;` + `SELECT COUNT(*) FROM information_schema.innodb_trx;` | Privilege probe: `PROCESS` gate for trx/processlist visibility (ERROR 1227 = report the gap, do not conclude from partial data) |

## Sessions and connections

| Command | Purpose |
|---------|---------|
| `mysql --batch --raw -e "SHOW PROCESSLIST;" \| head -40` | Current sessions; bound the output (global mutex on busy servers - I_S implementation) |
| `SELECT id,user,host,db,TIME AS seconds,state,LEFT(info,120) FROM performance_schema.processlist WHERE command<>'Sleep' AND info IS NOT NULL AND TIME>60 ORDER BY TIME DESC LIMIT 20;` | Active statements with visible SQL, highest processlist TIME first. Probe P_S in step zero (8.0.22+ with P_S on). Otherwise use I_S (global mutex, deprecated in MySQL). |
| `SELECT @@max_connections AS cap;` + `SHOW GLOBAL STATUS LIKE 'Threads_connected';` | Connection picture: cap vs currently connected - count via Threads_connected (no privilege, no P_S dependency, all versions; P_S COUNT(*) can silently undercount, see source gate) |
| `SHOW GLOBAL STATUS LIKE 'Max_used_connections%';` | High-water mark plus `Max_used_connections_time` - whether (and when) the cap was truly hit |
| `SHOW GLOBAL STATUS LIKE 'Aborted_connect%';` | Failing/aborted connection history |
| `SELECT user,host,COUNT(*) FROM performance_schema.processlist GROUP BY user,host ORDER BY 3 DESC LIMIT 10;` | Which accounts hold the connections (P_S detail query, not a count - subject to the source gate) |

## Locks and transactions

| Command | Purpose |
|---------|---------|
| MySQL 8 with Performance Schema on and readable: `performance_schema.data_lock_waits`. MariaDB: `information_schema.innodb_lock_waits` | Who blocks whom. Use the engine-specific joins to `innodb_trx` in SKILL.md (requires `PROCESS`) |
| `SELECT trx_mysql_thread_id, trx_query, trx_wait_started FROM information_schema.innodb_trx WHERE trx_state = 'LOCK WAIT' ORDER BY trx_wait_started LIMIT 20;` | Waiters only if MySQL Performance Schema is off or inaccessible. Requires `PROCESS` |
| `SELECT trx_id,trx_state,trx_started,trx_mysql_thread_id,LEFT(trx_query,120) FROM information_schema.innodb_trx ORDER BY trx_started LIMIT 10;` | Oldest open transactions |
| `SELECT @@innodb_lock_wait_timeout;` | How long victims wait before error 1205 |
| `mysql --batch --raw -e "SHOW ENGINE INNODB STATUS\G" \| sed -n '/^LATEST DETECTED DEADLOCK$/,/^TRANSACTIONS$/p' \| head -120` | Last deadlock only, ending at the TRANSACTIONS section (full output is tens of KB; `grep -E '^\*\*\* WE ROLL BACK'` when only the conclusion is needed) |
| `SELECT @@innodb_print_all_deadlocks;` | Whether deadlock history lands in the error log |
| `SELECT count(*) FROM performance_schema.data_locks;` | Overall lock pressure snapshot (MariaDB: `information_schema.innodb_locks`) |

## Slow queries and plans

| Command | Purpose |
|---------|---------|
| `SELECT @@slow_query_log, @@slow_query_log_file, @@long_query_time, @@log_output;` | Slow-log state and location (from the server, not a guessed path) |
| `performance_schema.events_statements_summary_by_digest` (see SKILL.md) | Top offenders by total time - works even when the slow log is off |
| `SHOW GLOBAL STATUS LIKE 'Slow_queries';` | Slow counter since restart |
| `EXPLAIN FORMAT=TREE <select>;` | Plan shape without executing |
| `command -v mysqldumpslow pt-query-digest` | Which offline analyzer exists for the log file |

## Index and table health

| Command | Purpose |
|---------|---------|
| `SELECT table_schema,table_name,redundant_index_name,dominant_index_name FROM sys.schema_redundant_indexes LIMIT 20;` | Redundant index pairs (bounded; MariaDB does not ship the sys schema - probe `SHOW TABLES FROM sys LIKE 'schema_%indexes';`) |
| `SELECT object_schema,object_name,index_name FROM sys.schema_unused_indexes WHERE object_schema NOT IN ('mysql','sys','performance_schema') LIMIT 20;` | Unused since restart (caveat: observation window; same MariaDB sys-schema gap) |
| `SELECT table_schema,table_name,ROUND((data_length+index_length)/1024/1024) AS mb,table_rows FROM information_schema.tables WHERE table_schema NOT IN ('mysql','sys','performance_schema','information_schema') ORDER BY (data_length+index_length) DESC LIMIT 15;` | Largest tables |

## Replication

The helper below disables vertical client defaults and uses escaped batch fields to keep one row per channel.
It normalizes CRLF (`\r\n`) client output and rejects embedded NUL bytes, trailing blank rows, and duplicate required columns before printing.
Use `mysql` for MySQL 8.0.22+ (`SHOW REPLICA STATUS`), `mysql-legacy`
for earlier 8.0 (`SHOW SLAVE STATUS`) or `mariadb` for MariaDB
(`SHOW ALL SLAVES STATUS`, including named connections). Append a
user-supplied `--defaults-extra-file=PATH` after the mode. If the client
fails, report the error. A successful empty result and a channel with
unknown lag (`NULL`) are distinct.

| Command | Purpose |
|---------|---------|
| `bash "<skill-dir>/scripts/mysql_replica_status.sh" mysql` | Replica health by channel, including the default channel, IO and SQL state, seconds behind and thread errors |
| `SELECT * FROM performance_schema.replication_connection_status;` | THIS instance as a replica: IO thread state and received position (empty on a pure source - not an error) |
| `SELECT * FROM performance_schema.replication_applier_status_by_worker;` | SQL thread state - the lag source when IO is healthy |
| `SHOW REPLICAS;` (`SHOW SLAVE HOSTS` before 8.0.22 / MariaDB; needs `REPLICATION SLAVE`) | Replicas attached to this source |
| `SHOW BINARY LOGS;` / `SHOW MASTER STATUS;` (source side; `SHOW BINARY LOG STATUS` from 8.2, old name removed in 8.4) | Binlog inventory and current write position |
| `SELECT @@log_bin, @@server_id;` + `SELECT @@gtid_mode;` (separate statements: `@@gtid_mode` errors on MariaDB and would take the whole compound statement down) + `SHOW VARIABLES LIKE 'binlog_format';` | Whether PITR and GTID tooling are available (8.0.34+ deprecates `binlog_format`, 8.4 removes it - the SHOW form returns empty instead of erroring there; MariaDB: no `gtid_mode`, see mapping table) |

## Capacity and files

| Command | Purpose |
|---------|---------|
| `SELECT name, ROUND(file_size/1024/1024) AS file_mb, ROUND(allocated_size/1024/1024) AS alloc_mb FROM information_schema.innodb_tablespaces ORDER BY allocated_size DESC LIMIT 15;` | Tablespace sizes (preferred; `information_schema.files` counts only open files and partial extents, so it skews low. MariaDB: `INNODB_SYS_TABLESPACES` lacks the size columns - use `df`/`du`) |
| `dir="$(bash "<skill-dir>/scripts/mysql_datadir.sh")" && df -h "$dir"` | Free space on the data filesystem. Run on the database host with access to the server's filesystem. The helper disables vertical client defaults and rejects C0/C1 control characters (including NUL), DEL, and invalid UTF-8 in the path (tab is allowed; valid multibyte UTF-8 paths are preserved even on Bash 3.2). |
| `SELECT @@innodb_buffer_pool_size;` + `free -h` | Buffer pool vs host memory (report only - sizing is the user's call) |
| `SHOW GLOBAL STATUS LIKE 'Innodb_buffer_pool_read%';` | Hit-rate ratio for the buffer pool |

Replace `<skill-dir>` with the directory containing `SKILL.md`. Pass any
user-supplied `--defaults-extra-file=<path>` after the script name. If
`mysql` fails or returns anything other than one absolute path, the check
stops before `df`. Check the dump destination separately on the host writing
the dump (see [backup preflight](../SKILL.md#backup-and-restore-governance));
the dump helper refuses to publish when its completion footer cannot be read.

## Not read-only (gated - never in the tables above)

| Command | Gate |
|---------|------|
| `EXPLAIN ANALYZE <select>;` | Really executes the statement: plain `SELECT`s only, user-confirmed on large/busy servers (no implicit LIMIT - the full statement runs). Multi-table `UPDATE`/`DELETE` really modify data and `FOR UPDATE`/`FOR SHARE` take row locks - refuse those outright, they are not confirmation-gated |
