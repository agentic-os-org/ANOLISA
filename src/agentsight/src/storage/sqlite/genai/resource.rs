//! Agent process resource sample persistence.

use rusqlite::params;
use serde::Serialize;
use serde_json::Value;
#[cfg(feature = "server")]
use serde_json::json;

use super::GenAISqliteStore;

/// Extra evidence for live samples, kept separate from the public session timeline.
#[derive(Clone)]
pub(crate) struct ResourceDetails {
    /// First observation and count for a rollup. Individual observations have no span.
    pub rollup: Option<(i64, u32)>,
    /// Platform start-time identifier used to distinguish reused PIDs.
    pub process_start_ticks: u64,
    /// Rate over the actual interval. Missing counters and sampling gaps stay null.
    pub write_bps: Option<u64>,
    /// Only rule transitions carry a payload.
    pub finding: Option<Value>,
}

/// One process-level resource observation.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct ResourceSample {
    /// Unix epoch nanoseconds, aligned with GenAI event timestamps.
    pub timestamp_ns: i64,
    /// Observed process ID.
    pub pid: i32,
    /// Agent discovery name, when available.
    pub agent_name: Option<String>,
    /// Process CPU usage where one fully utilized core equals 100%.
    pub cpu_percent: f64,
    /// Resident set size in bytes.
    pub memory_bytes: i64,
}

impl GenAISqliteStore {
    /// Inserts one sampling batch in a single SQLite transaction.
    #[cfg(target_os = "linux")]
    pub fn insert_resource_samples(
        &self,
        samples: &[ResourceSample],
    ) -> Result<(), Box<dyn std::error::Error>> {
        self.insert_resource_batch(samples.iter().map(|sample| (sample, None)))
    }

    /// Keep evidence paired with its own sample even across PID reuse within a transaction.
    pub(crate) fn insert_resource_batch<'a>(
        &self,
        rows: impl IntoIterator<Item = (&'a ResourceSample, Option<&'a ResourceDetails>)>,
    ) -> Result<(), Box<dyn std::error::Error>> {
        let mut rows = rows.into_iter().peekable();
        if rows.peek().is_none() {
            return Ok(());
        }
        let mut conn = self
            .conn
            .lock()
            .map_err(|error| format!("GenAI SQLite connection mutex poisoned: {error}"))?;
        let transaction = conn.transaction()?;
        {
            let mut statement = transaction.prepare_cached(
                "INSERT INTO agent_resource_samples
                 (timestamp_ns, pid, agent_name, cpu_percent, memory_bytes, anomalies,
                  process_start_ticks, write_bps, window_start_ns, sample_count)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)",
            )?;
            for (sample, detail) in rows {
                statement.execute(params![
                    sample.timestamp_ns,
                    sample.pid,
                    sample.agent_name,
                    sample.cpu_percent,
                    sample.memory_bytes,
                    detail
                        .and_then(|d| d.finding.as_ref())
                        .map(Value::to_string),
                    detail.map(|d| d.process_start_ticks),
                    detail.and_then(|d| d.write_bps),
                    detail.and_then(|d| d.rollup.map(|r| r.0)),
                    detail.and_then(|d| d.rollup.map(|r| r.1)).unwrap_or(1),
                ])?;
            }
        }
        transaction.commit()?;
        Ok(())
    }

    /// Offer live sampler targets even before their first alert.
    #[cfg(feature = "server")]
    pub(crate) fn recent_resource_targets(
        &self,
        now: i64,
    ) -> Result<Vec<Value>, Box<dyn std::error::Error>> {
        let conn = self
            .conn
            .lock()
            .map_err(|_| "GenAI SQLite mutex poisoned")?;
        let mut stmt = conn.prepare_cached(
            "SELECT pid,process_start_ticks,agent_name FROM (
            SELECT pid,process_start_ticks,agent_name,timestamp_ns,
            row_number() OVER (PARTITION BY pid ORDER BY timestamp_ns DESC,id DESC) AS rank
            FROM agent_resource_samples WHERE timestamp_ns BETWEEN ?1 AND ?2
            AND process_start_ticks IS NOT NULL) WHERE rank=1 ORDER BY timestamp_ns DESC LIMIT 500",
        )?;
        let rows = stmt.query_map(params![now - 105_000_000_000i64, now], |r| {
            Ok(json!({
                "pid":r.get::<_,i32>(0)?, "process_start_ticks":r.get::<_,i64>(1)?,
                "agent_name":r.get::<_,Option<String>>(2)?
            }))
        })?;
        Ok(rows.collect::<rusqlite::Result<_>>()?)
    }

    /// Queue at most one request for a recently observed generation.
    #[cfg(feature = "server")]
    pub(crate) fn request_file_diagnosis(
        &self,
        pid: i32,
        start: i64,
        now: i64,
    ) -> Result<bool, Box<dyn std::error::Error>> {
        let conn = self
            .conn
            .lock()
            .map_err(|_| "GenAI SQLite mutex poisoned")?;
        // Use the *latest* sample for this PID, even when the UI shows an older alert.
        // A minute summary can lag its newest sample by the pre-alert window.
        let changed = conn.execute(
            "INSERT INTO agent_file_diagnosis_requests(pid, process_start_ticks, requested_ns)
             SELECT ?1, ?2, ?3 WHERE ?2 = (
                SELECT process_start_ticks FROM agent_resource_samples
                WHERE pid=?1 AND timestamp_ns BETWEEN ?3-105000000000 AND ?3
                ORDER BY timestamp_ns DESC, id DESC LIMIT 1
             ) AND NOT EXISTS (
                SELECT 1 FROM agent_resource_samples
                WHERE pid=?1 AND process_start_ticks=?2 AND timestamp_ns > ?3-60000000000
                AND anomalies IS NOT NULL AND json_extract(anomalies,'$.file_diagnosis.status')
                    IN ('pending','complete','partial','unavailable','cancelled')
             )
             ON CONFLICT(pid,process_start_ticks) DO UPDATE SET requested_ns=excluded.requested_ns
             WHERE requested_ns < ?3-10000000000",
            params![pid, start, now],
        )?;
        Ok(changed == 1)
    }

    /// Claim once across collectors. An idle tick must never start a write transaction.
    pub(crate) fn take_file_requests(
        &self,
        now: i64,
    ) -> Result<Vec<(i32, u64, i64)>, Box<dyn std::error::Error>> {
        let conn = self
            .conn
            .lock()
            .map_err(|_| "GenAI SQLite mutex poisoned")?;
        let queued: bool = conn
            .prepare_cached("SELECT EXISTS(SELECT 1 FROM agent_file_diagnosis_requests)")?
            .query_row([], |row| row.get(0))?;
        if !queued {
            return Ok(Vec::new());
        }
        let mut stmt = conn.prepare_cached(
            "DELETE FROM agent_file_diagnosis_requests RETURNING pid,process_start_ticks,requested_ns",
        )?;
        let mut rows = stmt.query([])?;
        let mut requests = Vec::new();
        while let Some(row) = rows.next()? {
            let requested: i64 = row.get(2)?;
            if (now.saturating_sub(10_000_000_000)..=now).contains(&requested) {
                requests.push((row.get(0)?, row.get(1)?, requested));
            }
        }
        Ok(requests)
    }

    /// Update only the original pending observation. Retention can delete it mid-probe.
    pub(crate) fn finish_file_diagnosis(
        &self,
        pid: i32,
        timestamp: i64,
        original: &str,
        result: &Value,
    ) -> Result<(), Box<dyn std::error::Error>> {
        let conn = self
            .conn
            .lock()
            .map_err(|error| format!("GenAI SQLite connection mutex poisoned: {error}"))?;
        let updated = conn.execute(
            "UPDATE agent_resource_samples SET anomalies=json_set(anomalies,'$.file_diagnosis',json(?1))
             WHERE pid=?2 AND timestamp_ns=?3 AND anomalies=?4",
            params![result.to_string(), pid, timestamp, original],
        )?;
        if updated == 0 {
            log::debug!("Resource observation expired or changed for pid={pid} at {timestamp}");
        }
        Ok(())
    }

    /// Return only the selected process generation, even if its PID was recycled.
    #[cfg(feature = "server")]
    pub(crate) fn resource_trend(
        &self,
        pid: i32,
        process_start_ticks: i64,
        start_ns: i64,
        end_ns: i64,
    ) -> Result<Vec<Value>, Box<dyn std::error::Error>> {
        let conn = self
            .conn
            .lock()
            .map_err(|error| format!("GenAI SQLite connection mutex poisoned: {error}"))?;
        let mut statement = conn.prepare(
            "SELECT timestamp_ns / 1000000, write_bps, cpu_percent, window_start_ns / 1000000, sample_count
             FROM agent_resource_samples
             WHERE pid=?1 AND process_start_ticks=?2 AND timestamp_ns BETWEEN ?3 AND ?4
             ORDER BY timestamp_ns LIMIT 1000",
        )?;
        let rows =
            statement.query_map(params![pid, process_start_ticks, start_ns, end_ns], |row| {
                Ok(json!({
                    "time_ms": row.get::<_, i64>(0)?,
                    "window_start_ms":row.get::<_, Option<i64>>(3)?,
                    "sample_count":row.get::<_, u32>(4)?,
                    "write_bps": row.get::<_, Option<u64>>(1)?,
                    "cpu_percent": row.get::<_, f64>(2)?,
                }))
            })?;
        Ok(rows.collect::<rusqlite::Result<_>>()?)
    }

    /// Reads process evidence without joining to a potentially shorter session.
    #[cfg(feature = "server")]
    pub(crate) fn resource_anomalies(
        &self,
        start_ns: i64,
        end_ns: i64,
        pid: Option<i32>,
        agent_name: Option<&str>,
        limit: u32,
    ) -> Result<Vec<Value>, Box<dyn std::error::Error>> {
        let conn = self
            .conn
            .lock()
            .map_err(|error| format!("GenAI SQLite connection mutex poisoned: {error}"))?;
        let mut statement = conn.prepare(
            "SELECT timestamp_ns, pid, agent_name, anomalies FROM agent_resource_samples
             WHERE anomalies IS NOT NULL AND timestamp_ns BETWEEN ?1 AND ?2
               AND (?3 IS NULL OR pid = ?3) AND (?4 IS NULL OR agent_name = ?4)
             ORDER BY timestamp_ns DESC, id DESC LIMIT ?5",
        )?;
        let mut rows = statement.query(params![start_ns, end_ns, pid, agent_name, limit])?;
        let mut result = Vec::new();
        while let Some(row) = rows.next()? {
            let evidence: Value = serde_json::from_str(&row.get::<_, String>(3)?)?;
            let mut item = json!({
                "timestamp_ns": row.get::<_, i64>(0)?,
                "pid": row.get::<_, i32>(1)?,
                "agent_name": row.get::<_, Option<String>>(2)?,
                "process_start_ticks": evidence["process_start_ticks"],
                "events": evidence["events"],
            });
            if let Some(report) = evidence.get("file_diagnosis") {
                item["file_diagnosis"] = report.clone();
            }
            result.push(item);
        }
        Ok(result)
    }
}

#[cfg(target_os = "linux")]
#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(feature = "server")]
    #[test]
    fn manual_file_requests_check_freshness_generation_duplicates_and_expiry() {
        let store = GenAISqliteStore::new_with_path(
            std::path::Path::new(":memory:"),
            crate::config::PeriodicStoragePolicy::default(),
        )
        .unwrap();
        let now = 100_000_000_000;
        let sample = ResourceSample {
            timestamp_ns: now,
            pid: 42,
            agent_name: None,
            cpu_percent: 0.,
            memory_bytes: 0,
        };
        let details = ResourceDetails {
            rollup: None,
            process_start_ticks: 9,
            write_bps: None,
            finding: None,
        };
        store
            .insert_resource_batch([(&sample, Some(&details))])
            .unwrap();
        assert!(!store.request_file_diagnosis(42, 8, now).unwrap());
        assert!(
            !store
                .request_file_diagnosis(42, 9, now + 106_000_000_000)
                .unwrap()
        );
        assert!(store.request_file_diagnosis(42, 9, now).unwrap());
        assert!(!store.request_file_diagnosis(42, 9, now + 1).unwrap());
        assert_eq!(
            store.take_file_requests(now + 2).unwrap(),
            vec![(42, 9, now)]
        );
        assert!(store.take_file_requests(now + 3).unwrap().is_empty());
        assert!(store.request_file_diagnosis(42, 9, now + 4).unwrap());
        assert!(
            store
                .take_file_requests(now + 12_000_000_000)
                .unwrap()
                .is_empty()
        );
    }

    #[test]
    fn migration_preserves_old_resource_rows_and_is_idempotent() {
        let store = GenAISqliteStore::new_with_path(
            std::path::Path::new(":memory:"),
            crate::config::PeriodicStoragePolicy::default(),
        )
        .unwrap();
        let legacy = "DROP INDEX idx_resource_anomalies;
                      ALTER TABLE agent_resource_samples DROP COLUMN anomalies;
                      ALTER TABLE agent_resource_samples DROP COLUMN process_start_ticks;
                      ALTER TABLE agent_resource_samples DROP COLUMN write_bps;
                      INSERT INTO agent_resource_samples(timestamp_ns,pid,cpu_percent,memory_bytes)
                      VALUES (10,42,0,512);";
        store.conn.lock().unwrap().execute_batch(legacy).unwrap();
        store.init_tables().unwrap();
        store.init_tables().unwrap();
        let query = "SELECT memory_bytes FROM agent_resource_samples WHERE anomalies IS NULL";
        let conn = store.conn.lock().unwrap();
        let size: i64 = conn.query_row(query, [], |row| row.get(0)).unwrap();
        assert_eq!(size, 512);
    }

    #[test]
    fn inserting_empty_batch_is_a_noop() {
        let path = std::env::temp_dir().join(format!(
            "agentsight-empty-resource-{}-{}.db",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .expect("system clock after Unix epoch")
                .as_nanos()
        ));
        let store =
            GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
                .expect("resource test store");
        store
            .insert_resource_samples(&[])
            .expect("empty resource batch");
        drop(store);
        let _ = std::fs::remove_file(&path);
        let _ = std::fs::remove_file(format!("{}-wal", path.display()));
        let _ = std::fs::remove_file(format!("{}-shm", path.display()));
    }
}
