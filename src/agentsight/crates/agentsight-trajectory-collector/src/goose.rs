//! Read committed Goose sessions from an explicitly configured SQLite source.

mod convert;

use std::collections::{hash_map::DefaultHasher, HashSet};
use std::hash::{Hash, Hasher};
use std::path::{Path, PathBuf};
use std::time::Duration;

use agentsight_sqlite_lifecycle::{
    open_connection, retention_cutoff_ns, ConnectionMode, ConnectionOptions,
};
use anyhow::{ensure, Context, Result};
use rusqlite::{Connection, OptionalExtension};
use sha2::{Digest, Sha256};

use crate::store::{extract_user_message_previews, now_ns, TrajectoryRecord, TrajectoryStore};

const DATABASE_NAME: &str = "sessions.db";
const SOURCE: &str = "goose";
const SCHEMA_VERSION: i64 = 18;

pub(crate) fn discover_databases(scan_dirs: Option<&[PathBuf]>) -> Vec<PathBuf> {
    let mut seen = HashSet::new();
    scan_dirs
        .into_iter()
        .flatten()
        .map(|root| {
            if root.file_name().is_some_and(|name| name == DATABASE_NAME) && root.is_file() {
                root.clone()
            } else {
                root.join(DATABASE_NAME)
            }
        })
        .filter(|path| path.is_file())
        .filter_map(|path| path.canonicalize().ok())
        .filter(|path| seen.insert(path.clone()))
        .collect()
}

pub(crate) fn collect_database(
    store: &TrajectoryStore,
    database: &Path,
    retention_days: u64,
) -> Result<(usize, usize)> {
    let mut connection = open_connection(
        database,
        ConnectionOptions {
            mode: ConnectionMode::ReadOnlyExisting,
            busy_timeout: Duration::from_millis(500),
            enable_wal: false,
        },
    )?;
    let version: Option<i64> = connection
        .query_row("SELECT MAX(version) FROM schema_version", [], |row| {
            row.get(0)
        })
        .context("read Goose schema version")?;
    ensure!(
        version == Some(SCHEMA_VERSION),
        "unsupported Goose schema version {version:?}"
    );

    let mut namespace = Sha256::new();
    namespace.update(b"agentsight-goose-database-v1\0");
    namespace.update(database.as_os_str().as_encoded_bytes());
    let namespace = format!("{:x}", namespace.finalize());
    let ids = connection
        .prepare("SELECT id FROM sessions ORDER BY id")?
        .query_map([], |row| row.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let cutoff = if retention_days == 0 {
        None
    } else {
        let cutoff = retention_cutoff_ns(u64::try_from(now_ns()).unwrap_or(0), retention_days)?;
        Some(i64::try_from(cutoff).unwrap_or(i64::MAX))
    };

    let mut ingested = 0;
    for id in &ids {
        let session_id = format!("goose:{namespace}:{id}");
        match read_snapshot(&mut connection, id).and_then(|snapshot| {
            snapshot.map_or(Ok(false), |snapshot| {
                ingest(store, database, session_id, snapshot, cutoff)
            })
        }) {
            Ok(true) => ingested += 1,
            Ok(false) => {}
            Err(error) => log::warn!(
                "Goose session {id} in {} skipped: {error:#}",
                database.display()
            ),
        }
    }
    Ok((ids.len(), ingested))
}

#[derive(Hash)]
struct Snapshot {
    working_dir: String,
    model_config: Option<String>,
    input_tokens: Option<i64>,
    output_tokens: Option<i64>,
    messages: Vec<Message>,
}

#[derive(Hash)]
struct Message {
    role: String,
    content: String,
    metadata: Option<String>,
    timestamp: i64,
}

fn read_snapshot(connection: &mut Connection, id: &str) -> Result<Option<Snapshot>> {
    // Goose may commit to its WAL between queries. Close the read transaction
    // before converting or writing the destination to keep the snapshot short.
    let read = connection.transaction()?;
    let snapshot = read
        .query_row(
            "SELECT working_dir, model_config_json,
                    COALESCE((SELECT SUM(input_tokens) FROM usage_ledger WHERE session_id = ?1),
                             accumulated_input_tokens),
                    COALESCE((SELECT SUM(output_tokens) FROM usage_ledger WHERE session_id = ?1),
                             accumulated_output_tokens)
             FROM sessions WHERE id = ?1",
            [id],
            |row| {
                Ok(Snapshot {
                    working_dir: row.get(0)?,
                    model_config: row.get(1)?,
                    input_tokens: row.get(2)?,
                    output_tokens: row.get(3)?,
                    messages: Vec::new(),
                })
            },
        )
        .optional()?;
    let Some(mut snapshot) = snapshot else {
        return Ok(None);
    };
    snapshot.messages = read
        .prepare(
            "SELECT role, content_json, metadata_json, created_timestamp
             FROM messages WHERE session_id = ?1 ORDER BY created_timestamp, id",
        )?
        .query_map([id], |row| {
            Ok(Message {
                role: row.get(0)?,
                content: row.get(1)?,
                metadata: row.get(2)?,
                timestamp: row.get(3)?,
            })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    read.commit()?;
    Ok(Some(snapshot))
}

fn ingest(
    store: &TrajectoryStore,
    database: &Path,
    session_id: String,
    snapshot: Snapshot,
    cutoff: Option<i64>,
) -> Result<bool> {
    let file_path = database.to_string_lossy();
    let Some(last) = snapshot.messages.last() else {
        store.clear_source_session(&session_id, SOURCE, &file_path)?;
        return Ok(false);
    };
    let last_seen_ns = last.timestamp.saturating_mul(1_000_000_000);
    if cutoff.is_some_and(|cutoff| last_seen_ns < cutoff) {
        return Ok(false);
    }
    let mut hasher = DefaultHasher::new();
    "goose-schema-18-v2".hash(&mut hasher);
    snapshot.hash(&mut hasher);
    let fingerprint = (hasher.finish() as i64) | i64::MIN;
    if store.get_source_session_state(&session_id, SOURCE, &file_path)?
        == Some((fingerprint, last_seen_ns))
    {
        return Ok(false);
    }

    let trajectory = convert::convert(&session_id, &snapshot)?;
    if trajectory.steps.is_empty() {
        store.clear_source_session(&session_id, SOURCE, &file_path)?;
        return Ok(false);
    }
    let atif_json = serde_json::to_string(&trajectory.to_json_value()?)?;
    let (first_user_message, last_user_message) = extract_user_message_previews(&atif_json);
    let project = Path::new(&snapshot.working_dir)
        .file_name()
        .and_then(|name| name.to_str())
        .unwrap_or("(default)");
    store.upsert_trajectory(&TrajectoryRecord {
        session_id,
        schema_version: trajectory.schema_version.clone(),
        agent_name: trajectory.agent.name.clone(),
        model_name: trajectory.agent.model_name.clone(),
        num_steps: i64::try_from(trajectory.steps.len())?,
        total_prompt_tokens: snapshot.input_tokens.filter(|count| *count >= 0),
        total_completion_tokens: snapshot.output_tokens.filter(|count| *count >= 0),
        start_time: trajectory
            .steps
            .first()
            .and_then(|step| step.timestamp.clone()),
        end_time: crate::last_activity(&trajectory),
        first_user_message,
        last_user_message,
        atif_json,
        project: project.to_owned(),
        source: SOURCE.to_owned(),
        is_subagent: false,
        file_path: file_path.into_owned(),
        file_size: fingerprint,
        file_mtime_ns: last_seen_ns,
    })?;
    Ok(true)
}
