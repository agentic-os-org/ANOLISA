//! Private, bounded projection of AW public objects and their durable chain checkpoints.

use anyhow::{Context, Result, ensure};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde_json::{Value, json};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};

use super::Storage;
use crate::database::{
    DatabaseAccess, DatabaseCoverage, DatabaseId, DatabaseManager, DatabaseRole, DatabaseSpec,
};

const FILE: &str = "audit.db";
const MAX_MIB: i64 = 64;

pub(crate) struct AwAuditStore {
    conn: Connection,
    // Monotonic column flag: true once `aw_ingestion.last_success_at` is
    // present; re-probed while false so a read-only handle observes concurrent
    // migrations without failing on pre-migration databases.
    has_last_success_at: AtomicBool,
}

pub(crate) struct Chain {
    pub(crate) id: String,
    pub(crate) cursor: Option<Value>,
    pub(crate) gap: Option<String>,
}

pub(crate) struct Page<'a> {
    pub(crate) cursor: &'a Value,
    pub(crate) done: bool,
    pub(crate) event: &'a Value,
    pub(crate) records: &'a [Value],
}

impl Storage {
    pub(crate) fn open_aw_audit(base: &Path) -> Result<AwAuditStore> {
        let path = base.join("aw-audit").join(FILE);
        let manager = DatabaseManager::new(
            DatabaseRole::Server,
            [DatabaseSpec::new(
                DatabaseId::AwAudit,
                path,
                DatabaseAccess::ReadWrite,
                DatabaseCoverage::Partial,
            )],
        )?;
        Ok(manager.open_read_write(DatabaseId::AwAudit, AwAuditStore::open)?)
    }

    pub(crate) fn query_aw_audit(base: &Path) -> Result<AwAuditStore> {
        let path = base.join("aw-audit").join(FILE);
        Ok(DatabaseManager::open_query(
            DatabaseId::AwAudit,
            path,
            DatabaseCoverage::Partial,
            AwAuditStore::open_read_only,
        )?)
    }
}

impl AwAuditStore {
    fn open_read_only(path: &Path) -> Result<Self> {
        let conn = crate::private_sqlite::read_private_connection(path)?;
        Ok(Self {
            conn,
            // Probe lazily on first query so opening does not read the schema
            // (and potentially materialize WAL sidecars) before any query runs.
            has_last_success_at: AtomicBool::new(false),
        })
    }

    fn probe_last_success_at(conn: &Connection) -> Result<bool> {
        Ok(super::sqlite::table_has_column(
            conn,
            "aw_ingestion",
            "last_success_at",
        )?)
    }

    fn has_last_success_at(&self) -> Result<bool> {
        if self.has_last_success_at.load(Ordering::Acquire) {
            return Ok(true);
        }
        let present = Self::probe_last_success_at(&self.conn)?;
        if present {
            self.has_last_success_at.store(true, Ordering::Release);
        }
        Ok(present)
    }
    fn open(path: &Path) -> Result<Self> {
        let directory = path
            .parent()
            .context("AW audit database has no parent directory")?;
        let mut connection = crate::private_sqlite::open_private_connection(directory, FILE)?;
        let page_size: i64 = connection.query_row("PRAGMA page_size", [], |row| row.get(0))?;
        connection.pragma_update(None, "synchronous", "FULL")?;
        connection.pragma_update(None, "max_page_count", MAX_MIB * 1024 * 1024 / page_size)?;
        let transaction = connection.transaction_with_behavior(TransactionBehavior::Immediate)?;
        transaction.execute_batch(
            "CREATE TABLE IF NOT EXISTS aw_chains (
                source TEXT NOT NULL, chain TEXT NOT NULL, cursor TEXT, done INTEGER NOT NULL DEFAULT 0,
                checked_at INTEGER NOT NULL DEFAULT 0, gap TEXT,
                PRIMARY KEY (source, chain)
             );
             CREATE TABLE IF NOT EXISTS aw_ingestion (
                source TEXT PRIMARY KEY, checked_at INTEGER NOT NULL, state TEXT NOT NULL, last_success_at INTEGER
             );
             CREATE TABLE IF NOT EXISTS aw_ingestion_inputs (
                binary BLOB NOT NULL, state_dir BLOB NOT NULL, source TEXT NOT NULL,
                PRIMARY KEY (binary, state_dir)
             );
             CREATE INDEX IF NOT EXISTS aw_chains_pending
                ON aw_chains(source, checked_at, chain) WHERE done=0;
             CREATE TABLE IF NOT EXISTS aw_objects (
                source TEXT NOT NULL, uid TEXT NOT NULL, chain TEXT NOT NULL, sequence INTEGER NOT NULL,
                occurred_at INTEGER NOT NULL, instance TEXT NOT NULL, session TEXT, call TEXT, body TEXT NOT NULL,
                PRIMARY KEY (source, uid), UNIQUE (source, chain, sequence)
             );
             CREATE INDEX IF NOT EXISTS aw_objects_timeline ON aw_objects(source, occurred_at, chain, sequence);"
        )?;
        let has_last_success = Self::probe_last_success_at(&transaction)?;
        if !has_last_success {
            transaction.execute_batch(
                "ALTER TABLE aw_ingestion ADD COLUMN last_success_at INTEGER;
                 UPDATE aw_ingestion SET last_success_at=checked_at, state='unknown'
                    WHERE state='reachable';
                 DROP INDEX IF EXISTS aw_chains_schedule;",
            )?;
        }
        transaction.commit()?;
        Ok(Self {
            conn: connection,
            has_last_success_at: AtomicBool::new(true),
        })
    }

    pub(crate) fn configured_source(
        &self,
        binary: &Path,
        state_dir: &Path,
    ) -> Result<Option<String>> {
        Ok(self
            .conn
            .query_row(
                "SELECT source FROM aw_ingestion_inputs WHERE binary=?1 AND state_dir=?2",
                params![
                    binary.as_os_str().as_encoded_bytes(),
                    state_dir.as_os_str().as_encoded_bytes()
                ],
                |row| row.get(0),
            )
            .optional()?)
    }

    pub(crate) fn bind_source(&self, binary: &Path, state_dir: &Path, source: &str) -> Result<()> {
        self.conn.execute(
            "INSERT INTO aw_ingestion_inputs(binary,state_dir,source) VALUES (?1,?2,?3)
             ON CONFLICT(binary,state_dir) DO UPDATE SET source=excluded.source",
            params![
                binary.as_os_str().as_encoded_bytes(),
                state_dir.as_os_str().as_encoded_bytes(),
                source
            ],
        )?;
        Ok(())
    }

    pub(crate) fn status(&self, source: &str, state: &str) -> Result<()> {
        self.conn.execute(
            "INSERT INTO aw_ingestion(source,checked_at,state,last_success_at)
             VALUES (?1, CAST(unixepoch('subsec')*1000 AS INTEGER), ?2,
                CASE WHEN ?2='reachable' THEN CAST(unixepoch('subsec')*1000 AS INTEGER) END)
             ON CONFLICT(source) DO UPDATE SET checked_at=excluded.checked_at,state=excluded.state,
                last_success_at=COALESCE(excluded.last_success_at,aw_ingestion.last_success_at)",
            params![source, state],
        )?;
        Ok(())
    }

    pub(crate) fn discover(&mut self, source: &str, keys: &[String]) -> Result<()> {
        let transaction = self.conn.transaction()?;
        for key in keys {
            transaction.execute(
                "INSERT OR IGNORE INTO aw_chains(source, chain) VALUES (?1, ?2)",
                params![source, key],
            )?;
        }
        transaction.commit()?;
        Ok(())
    }

    pub(crate) fn next_chains(&self, source: &str) -> Result<Vec<Chain>> {
        let mut statement = self.conn.prepare_cached(
            "SELECT chain, cursor, gap FROM aw_chains WHERE source=?1 AND done=0 ORDER BY checked_at, chain LIMIT 4",
        )?;
        let mut chains = Vec::new();
        let mut rows = statement.query([source])?;
        while let Some(row) = rows.next()? {
            let cursor: Option<String> = row.get(1)?;
            chains.push(Chain {
                id: row.get(0)?,
                cursor: cursor.as_deref().map(serde_json::from_str).transpose()?,
                gap: row.get(2)?,
            });
        }
        Ok(chains)
    }

    pub(crate) fn gap(&self, source: &str, chain: &Chain, code: &str) -> Result<()> {
        self.conn.execute(
            "UPDATE aw_chains SET gap=?1, checked_at=CAST(unixepoch('subsec')*1000 AS INTEGER) WHERE source=?2 AND chain=?3 AND done=0 AND cursor IS ?4",
            params![code, source, chain.id, chain.cursor.as_ref().map(Value::to_string)],
        )?;
        Ok(())
    }

    pub(crate) fn commit(&mut self, source: &str, chain: &Chain, page: Page<'_>) -> Result<()> {
        let transaction = self
            .conn
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let expected = chain.cursor.as_ref().map(Value::to_string);
        let updated = transaction.execute(
            "UPDATE aw_chains SET cursor=?1, done=?2, gap=NULL, checked_at=CAST(unixepoch('subsec')*1000 AS INTEGER)
             WHERE source=?3 AND chain=?4 AND done=0 AND cursor IS ?5",
            params![page.cursor.to_string(), page.done, source, chain.id, expected],
        )?;
        if updated == 0 {
            return Ok(());
        }
        for (sequence, object) in
            std::iter::once((-1, page.event)).chain(page.records.iter().map(|record| {
                (
                    record["data"]["chain"]["sequence"].as_i64().unwrap_or(-1),
                    record,
                )
            }))
        {
            let meta = &object["metadata"];
            let subject = &object["data"]["subject"];
            let uid = meta["uid"].as_str().context("missing AW object identity")?;
            let created = meta["createdAt"]
                .as_str()
                .context("missing AW object timestamp")?;
            let occurred_at = chrono::DateTime::parse_from_rfc3339(created)?.timestamp_millis();
            let instance = subject["instanceId"]
                .as_str()
                .context("missing AW instance identity")?;
            let mut canonical = object.clone();
            canonical.sort_all_objects();
            let body = canonical.to_string();
            ensure!(
                body.len() <= 64 * 1024,
                "AW metadata object exceeds byte limit"
            );
            let previous: Option<String> = transaction
                .query_row(
                    "SELECT body FROM aw_objects WHERE source=?1 AND uid=?2",
                    params![source, uid],
                    |row| row.get(0),
                )
                .optional()?;
            if let Some(previous) = previous {
                ensure!(previous == body, "conflicting immutable AW audit object");
                continue;
            }
            transaction.execute(
                "INSERT INTO aw_objects(source,uid,chain,sequence,occurred_at,instance,session,call,body)
                 VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9)",
                params![source, uid, chain.id, sequence, occurred_at, instance,
                    subject["sessionId"].as_str(), subject["toolCallId"].as_str(), body],
            )?;
        }
        transaction.commit()?;
        Ok(())
    }

    pub(crate) fn query(
        &self,
        source: &str,
        instance: Option<&str>,
        from_ms: i64,
        to_ms: i64,
    ) -> Result<Value> {
        let (total, pending, gaps, last_check_ms): (i64, i64, i64, i64) = self.conn.query_row(
            "SELECT count(*), count(*) FILTER (WHERE done=0),
             count(*) FILTER (WHERE done=0 AND gap IS NOT NULL),
             COALESCE(max(checked_at),0) FROM aw_chains WHERE source=?1",
            [source],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
        )?;
        // Mirror the read-write migration (`open`) for pre-`last_success_at`
        // databases without mutating the read-only file.
        const INGESTION_WITH_LAST_SUCCESS: &str =
            "SELECT checked_at, state, last_success_at FROM aw_ingestion WHERE source=?1";
        const INGESTION_LEGACY: &str = "SELECT checked_at,
                 CASE WHEN state='reachable' THEN 'unknown' ELSE state END,
                 CASE WHEN state='reachable' THEN checked_at END
             FROM aw_ingestion WHERE source=?1";
        let ingestion_sql = if self.has_last_success_at()? {
            INGESTION_WITH_LAST_SUCCESS
        } else {
            INGESTION_LEGACY
        };
        let ingestion: Option<(i64, String, Option<i64>)> = self
            .conn
            .query_row(ingestion_sql, [source], |row| {
                Ok((row.get(0)?, row.get(1)?, row.get(2)?))
            })
            .optional()?;
        let mut statement = self.conn.prepare_cached(
            "SELECT body FROM aw_objects WHERE source=?1 AND (?2 IS NULL OR instance=?2)
             AND occurred_at>=?3 AND occurred_at<?4 ORDER BY occurred_at DESC, chain, sequence LIMIT 101",
        )?;
        let bodies = statement.query_map(params![source, instance, from_ms, to_ms], |row| {
            row.get::<_, String>(0)
        })?;
        let objects = bodies
            .map(|body| Ok(serde_json::from_str::<Value>(&body?)?))
            .collect::<Result<Vec<_>>>()?;
        let mut statement = self.conn.prepare_cached(
            "SELECT chain, gap FROM aw_chains WHERE source=?1 AND done=0 AND gap IS NOT NULL
             ORDER BY checked_at DESC LIMIT 100",
        )?;
        let gaps_sample = statement
            .query_map([source], |row| {
                Ok(json!({
                    "chain_id": row.get::<_, String>(0)?, "code": row.get::<_, String>(1)?
                }))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        Ok(
            json!({"source_id":source,"chains":total,"pending":pending,"gaps":gaps,
            "recent_gaps":gaps_sample, "last_check_ms":last_check_ms,
            "ingestion":ingestion.map(|(time,state,last_success)| json!({
                "checked_at_ms":time, "state":state, "last_success_at_ms":last_success
            })),
            "truncated":objects.len() > 100, "objects":&objects[..objects.len().min(100)]}),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn query_reads_legacy_aw_ingestion_without_last_success_at_and_observes_migration() {
        let dir = tempfile::tempdir().unwrap();
        let aw_dir = dir.path().join("aw-audit");
        {
            let conn = crate::private_sqlite::open_private_connection(&aw_dir, FILE).unwrap();
            conn.execute_batch(
                "CREATE TABLE aw_chains (
                    source TEXT NOT NULL, chain TEXT NOT NULL, cursor TEXT, done INTEGER NOT NULL DEFAULT 0,
                    checked_at INTEGER NOT NULL DEFAULT 0, gap TEXT,
                    PRIMARY KEY (source, chain)
                 );
                 CREATE TABLE aw_ingestion (
                    source TEXT PRIMARY KEY, checked_at INTEGER NOT NULL, state TEXT NOT NULL
                 );
                 CREATE TABLE aw_objects (
                    source TEXT NOT NULL, uid TEXT NOT NULL, chain TEXT NOT NULL, sequence INTEGER NOT NULL,
                    occurred_at INTEGER NOT NULL, instance TEXT NOT NULL, session TEXT, call TEXT, body TEXT NOT NULL,
                    PRIMARY KEY (source, uid), UNIQUE (source, chain, sequence)
                 );
                 INSERT INTO aw_ingestion(source, checked_at, state) VALUES ('src-ok', 1700000001000, 'reachable');
                 INSERT INTO aw_ingestion(source, checked_at, state) VALUES ('src-err', 1700000002000, 'unreachable');",
            )
            .unwrap();
        }

        let wal_path = aw_dir.join(format!("{FILE}-wal"));
        let shm_path = aw_dir.join(format!("{FILE}-shm"));
        assert!(!wal_path.exists() && !shm_path.exists());

        let ro = Storage::query_aw_audit(dir.path()).expect("read-only open on legacy aw-audit db");
        assert!(!wal_path.exists() && !shm_path.exists());
        let reachable = ro.query("src-ok", None, 0, i64::MAX).unwrap();
        assert_eq!(reachable["ingestion"]["checked_at_ms"], 1700000001000i64);
        assert_eq!(reachable["ingestion"]["state"], "unknown");
        assert_eq!(
            reachable["ingestion"]["last_success_at_ms"],
            1700000001000i64
        );

        let unreachable = ro.query("src-err", None, 0, i64::MAX).unwrap();
        assert_eq!(unreachable["ingestion"]["checked_at_ms"], 1700000002000i64);
        assert_eq!(unreachable["ingestion"]["state"], "unreachable");
        assert!(unreachable["ingestion"]["last_success_at_ms"].is_null());

        // Verify schema was not mutated on disk by the read-only query.
        let check_conn =
            crate::private_sqlite::read_private_connection(&aw_dir.join(FILE)).unwrap();
        assert!(!AwAuditStore::probe_last_success_at(&check_conn).unwrap());
        drop(check_conn);

        // Concurrent migration via read-write open + status update must become
        // visible immediately on the already-open read-only handle.
        let rw = Storage::open_aw_audit(dir.path()).unwrap();
        rw.status("src-ok", "reachable").unwrap();

        let after = ro.query("src-ok", None, 0, i64::MAX).unwrap();
        assert_eq!(after["ingestion"]["state"], "reachable");
        assert!(after["ingestion"]["last_success_at_ms"].as_i64().is_some());
    }

    #[test]
    fn query_and_reopen_survive_a_table_shadowing_the_probe_function() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("aw-audit").join(FILE);
        let rw = Storage::open_aw_audit(dir.path()).unwrap();
        rw.status("src-ok", "reachable").unwrap();
        rw.conn
            .execute_batch("CREATE TABLE pragma_table_info (note TEXT);")
            .unwrap();
        drop(rw);

        assert!(AwAuditStore::open(&path).is_ok());
        let ro = Storage::query_aw_audit(dir.path()).unwrap();
        let status = ro.query("src-ok", None, 0, i64::MAX).unwrap();
        assert_eq!(status["ingestion"]["state"], "reachable");
        assert!(status["ingestion"]["last_success_at_ms"].as_i64().is_some());
    }

    #[test]
    fn query_still_errors_when_aw_tables_are_missing() {
        let dir = tempfile::tempdir().unwrap();
        let aw_dir = dir.path().join("aw-audit");
        {
            let conn = crate::private_sqlite::open_private_connection(&aw_dir, FILE).unwrap();
            conn.execute_batch("CREATE TABLE unrelated (id INTEGER PRIMARY KEY);")
                .unwrap();
        }

        let ro = Storage::query_aw_audit(dir.path()).unwrap();
        assert!(ro.query("src-ok", None, 0, i64::MAX).is_err());
    }
}
