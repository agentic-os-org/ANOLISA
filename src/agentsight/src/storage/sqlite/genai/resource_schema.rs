//! Shared schema for process resource observations on Linux and macOS.

/// Create or extend the resource tables without rewriting existing observations.
pub(super) fn initialize(conn: &rusqlite::Connection) -> rusqlite::Result<()> {
    conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS agent_file_diagnosis_requests (
                pid INTEGER NOT NULL,
                process_start_ticks INTEGER NOT NULL,
                requested_ns INTEGER NOT NULL,
                PRIMARY KEY(pid, process_start_ticks)
            );
            CREATE TABLE IF NOT EXISTS agent_resource_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp_ns INTEGER NOT NULL,
                pid INTEGER NOT NULL,
                agent_name TEXT,
                cpu_percent REAL NOT NULL,
                memory_bytes INTEGER NOT NULL,
                anomalies TEXT,
                process_start_ticks INTEGER,
                write_bps INTEGER,
                window_start_ns INTEGER,
                sample_count INTEGER NOT NULL DEFAULT 1
            );
            CREATE INDEX IF NOT EXISTS idx_resource_pid_timestamp
                ON agent_resource_samples(pid, timestamp_ns);
            CREATE INDEX IF NOT EXISTS idx_resource_timestamp
                ON agent_resource_samples(timestamp_ns);",
    )?;
    // Trace and serve may upgrade the same database concurrently.
    let has_column = |name: &str| {
        conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM pragma_table_info('agent_resource_samples')
                               WHERE name = ?1)",
            [name],
            |row| row.get::<_, bool>(0),
        )
    };
    for (name, migration) in [
        (
            "window_start_ns",
            "ALTER TABLE agent_resource_samples ADD COLUMN window_start_ns INTEGER",
        ),
        (
            "sample_count",
            "ALTER TABLE agent_resource_samples ADD COLUMN sample_count INTEGER NOT NULL DEFAULT 1",
        ),
        (
            "anomalies",
            "ALTER TABLE agent_resource_samples ADD COLUMN anomalies TEXT",
        ),
        (
            "process_start_ticks",
            "ALTER TABLE agent_resource_samples ADD COLUMN process_start_ticks INTEGER",
        ),
        (
            "write_bps",
            "ALTER TABLE agent_resource_samples ADD COLUMN write_bps INTEGER",
        ),
    ] {
        if !has_column(name)?
            && let Err(error) = conn.execute_batch(migration)
            && !has_column(name)?
        {
            return Err(error);
        }
    }
    conn.execute_batch(
        "CREATE INDEX IF NOT EXISTS idx_resource_anomalies
             ON agent_resource_samples(timestamp_ns, id) WHERE anomalies IS NOT NULL",
    )?;

    Ok(())
}
