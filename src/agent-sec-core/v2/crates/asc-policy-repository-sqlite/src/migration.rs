//! Ordered schema upgrades before current-format records are decoded.
use crate::RepositoryError;
use crate::table::POLICY_TABLES;
use asc_policy_repository::StoreError;
use rusqlite::{Connection, Transaction, TransactionBehavior};

/// Each entry upgrades version N to N+1, including any persisted JSON conversion.
/// Append steps; never reorder or change a released step. A step must not
/// commit, set `user_version` or perform external I/O.
type Migration = fn(&Transaction<'_>) -> Result<(), RepositoryError>;

const MIGRATIONS: &[Migration] = &[
    initialize_v1,
    add_policy_generation,
    crate::cedar_migration::upgrade,
    add_container_identity,
    add_session_identity,
    add_cgroup_deployments,
];

/// Stages all missing steps. The caller commits after validating the resulting database.
/// # Errors
/// Rejects unsupported versions, nonempty unversioned databases and failed upgrades.
pub(crate) fn stage_migrations(
    connection: &mut Connection,
) -> Result<Transaction<'_>, RepositoryError> {
    stage_steps(connection, MIGRATIONS)
}

fn stage_steps<'a>(
    connection: &'a mut Connection,
    migrations: &[Migration],
) -> Result<Transaction<'a>, RepositoryError> {
    let transaction = connection.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let version: i64 = transaction.pragma_query_value(None, "user_version", |r| r.get(0))?;
    let current = usize::try_from(version).map_err(|_| StoreError::Incompatible)?;
    if current > migrations.len() {
        return Err(StoreError::Incompatible.into());
    }
    for (index, step) in migrations.iter().enumerate().skip(current) {
        step(&transaction)?;
        let next = i64::try_from(index + 1).map_err(|_| StoreError::Incompatible)?;
        transaction.pragma_update(None, "user_version", next)?;
    }
    Ok(transaction)
}

fn initialize_v1(transaction: &Transaction<'_>) -> Result<(), RepositoryError> {
    let count: i64 =
        transaction.query_row("SELECT count(*) FROM sqlite_schema", [], |r| r.get(0))?;
    if count != 0 {
        return Err(StoreError::Incompatible.into());
    }
    for table in POLICY_TABLES {
        transaction.execute_batch(&table.create_table_sql())?;
        for index in table.indexes {
            transaction.execute_batch(&table.create_index_sql(index))?;
        }
    }
    Ok(())
}

fn add_policy_generation(transaction: &Transaction<'_>) -> Result<(), RepositoryError> {
    transaction.execute_batch(
        "CREATE TABLE policy_generation(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            generation INTEGER NOT NULL CHECK(generation>=0)) STRICT;
         INSERT INTO policy_generation VALUES (1,0);",
    )?;
    Ok(())
}

fn add_container_identity(tx: &Transaction<'_>) -> Result<(), RepositoryError> {
    // Rebuilding a table also drops its triggers and indices. Reject schema drift
    // before it can disappear, keeping the previous repository's strict-open contract.
    let old = POLICY_TABLES
        .iter()
        .find(|t| t.name == "bindings")
        .ok_or(StoreError::Incompatible)?;
    let expected = old.create_table_sql().replacen(" IF NOT EXISTS", "", 1);
    let actual: String = tx.query_row(
        "SELECT sql FROM sqlite_schema WHERE type='table' AND name='bindings'",
        [],
        |r| r.get(0),
    )?;
    let dependent_sql = tx
        .prepare("SELECT sql FROM sqlite_schema WHERE tbl_name='bindings' AND type IN ('index','trigger') AND sql IS NOT NULL ORDER BY name")?
        .query_map([], |r| r.get::<_, String>(0))?
        .collect::<Result<Vec<_>, _>>()?;
    let expected_indexes = old.indexes.iter().map(|index| {
        old.create_index_sql(index)
            .replacen(" IF NOT EXISTS", "", 1)
    });
    if actual != expected || dependent_sql.into_iter().ne(expected_indexes) {
        return Err(StoreError::Incompatible.into());
    }
    tx.execute_batch(include_str!("container_identity.sql"))?;
    Ok(())
}

fn add_session_identity(tx: &Transaction<'_>) -> Result<(), RepositoryError> {
    // The v4 migration creates the table, then its single index. Refuse
    // drift before rebuilding, including unexpected triggers or indices.
    let v4 = include_str!("container_identity.sql")
        .split(';')
        .map(str::trim)
        .filter(|sql| sql.starts_with("CREATE "));
    let actual = tx
        .prepare(
            "SELECT sql FROM sqlite_schema WHERE tbl_name='bindings' AND sql IS NOT NULL
             ORDER BY type='table' DESC,name",
        )?
        .query_map([], |r| r.get::<_, String>(0))?
        .collect::<Result<Vec<_>, _>>()?;
    if actual.iter().map(String::as_str).ne(v4) {
        return Err(StoreError::Incompatible.into());
    }
    tx.execute_batch(include_str!("session_identity.sql"))?;
    Ok(())
}

fn add_cgroup_deployments(tx: &Transaction<'_>) -> Result<(), RepositoryError> {
    tx.execute_batch(include_str!("cgroup_deployments.sql"))?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn apply_migrations(
        connection: &mut Connection,
        migrations: &[Migration],
    ) -> Result<(), RepositoryError> {
        Ok(stage_steps(connection, migrations)?.commit()?)
    }

    fn version(connection: &Connection) -> i64 {
        connection
            .pragma_query_value(None, "user_version", |r| r.get(0))
            .unwrap()
    }

    #[test]
    fn container_upgrade_preserves_an_unrecognized_v3_schema_for_inspection() {
        let mut connection = Connection::open_in_memory().unwrap();
        apply_migrations(&mut connection, &MIGRATIONS[..3]).unwrap();
        connection
            .execute_batch(
                "DROP INDEX bindings_by_scope;
                 CREATE INDEX bindings_by_scope ON bindings(policy_id);",
            )
            .unwrap();
        assert!(apply_migrations(&mut connection, MIGRATIONS).is_err());
        assert_eq!(version(&connection), 3);
        let column: String = connection
            .query_row(
                "SELECT name FROM pragma_index_info('bindings_by_scope')",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(column, "policy_id");
    }

    #[test]
    fn session_upgrade_rejects_schema_drift_before_rebuilding_bindings() {
        let mut db = Connection::open_in_memory().unwrap();
        apply_migrations(&mut db, &MIGRATIONS[..4]).unwrap();
        db.execute_batch("CREATE INDEX unexpected ON bindings(policy_id)")
            .unwrap();
        assert!(matches!(
            apply_migrations(&mut db, MIGRATIONS),
            Err(RepositoryError::Storage(StoreError::Incompatible))
        ));
        assert_eq!(version(&db), 4);
        db.execute_batch("DROP INDEX unexpected").unwrap();
        apply_migrations(&mut db, MIGRATIONS).unwrap();
    }

    #[test]
    fn session_upgrade_preserves_v4_targets_and_enforces_group_uniqueness() {
        let mut db = Connection::open_in_memory().unwrap();
        apply_migrations(&mut db, &MIGRATIONS[..4]).unwrap();
        db.execute_batch(
            "INSERT INTO scopes VALUES ('s', '{}', 'ACTIVE', NULL, 0);
             INSERT INTO bindings (binding_id,scope_id,policy_id,boot_id,container_identity,
                binding_revision,spec_json,phase,status_version,deployments_json,
                last_write_id,last_write_digest,last_write_result_json)
             VALUES ('all','s','p','boot','{}',3,'{}','DELETE_FAILED',7,'[1]',
                'receipt',zeroblob(32),'{}');",
        )
        .unwrap();
        apply_migrations(&mut db, MIGRATIONS).unwrap();
        let preserved: bool = db
            .query_row(
                "SELECT session_id IS NULL AND container_identity='{}' AND phase='DELETE_FAILED'
               AND binding_revision=3 AND status_version=7 AND deployments_json='[1]'
               AND last_write_id='receipt' AND last_write_digest=zeroblob(32)
               AND last_write_result_json='{}' FROM bindings WHERE binding_id='all'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert!(preserved);
        let insert = |id: &str, session: Option<&str>| {
            db.execute(
                "INSERT INTO bindings (binding_id,scope_id,policy_id,boot_id,container_identity,
                    binding_revision,spec_json,phase,status_version,deployments_json,session_id)
                 VALUES (?1,'s','p','boot','{}',1,'{}','PENDING_APPLY',1,'[]',?2)",
                rusqlite::params![id, session],
            )
        };
        for session in ["A", "a", "B", "All"] {
            insert(session, Some(session)).unwrap();
        }
        for invalid in [None, Some(""), Some(" "), Some("A")] {
            assert_eq!(
                insert("duplicate", invalid)
                    .unwrap_err()
                    .sqlite_error_code(),
                Some(rusqlite::ErrorCode::ConstraintViolation),
            );
        }
    }

    #[test]
    fn current_database_is_not_initialized_again() {
        let mut connection = Connection::open_in_memory().unwrap();
        apply_migrations(&mut connection, &[initialize_v1]).unwrap();
        assert_eq!(version(&connection), 1);
        connection
            .execute("INSERT INTO policies VALUES ('kept',1,NULL)", [])
            .unwrap();
        apply_migrations(&mut connection, MIGRATIONS).unwrap();
        assert_eq!(version(&connection), 6);
        connection
            .execute("UPDATE policy_generation SET generation=7", [])
            .unwrap();
        apply_migrations(&mut connection, MIGRATIONS).unwrap();
        assert_eq!(
            connection
                .query_row("SELECT generation FROM policy_generation", [], |r| r
                    .get::<_, u64>(0))
                .unwrap(),
            7
        );
        assert_eq!(
            connection
                .query_row("SELECT policy_id FROM policies", [], |r| r
                    .get::<_, String>(0))
                .unwrap(),
            "kept"
        );
    }

    #[test]
    fn initialized_tables_enforce_lifecycle_and_identity_constraints() {
        let mut connection = Connection::open_in_memory().unwrap();
        connection
            .pragma_update(None, "foreign_keys", true)
            .unwrap();
        apply_migrations(&mut connection, MIGRATIONS).unwrap();
        connection.execute_batch(
            "INSERT INTO scopes VALUES ('s', '{}', 'ACTIVE', NULL, 0);
             INSERT INTO bindings (binding_id, scope_id, policy_id, boot_id, pid_namespace,
                 pid, start_time, binding_revision, spec_json, phase, status_version, deployments_json)
             VALUES ('b', 's', 'p', 'boot', 'ns', 1, '1', 1, '{}', 'PENDING_APPLY', 1, '[]')",
        ).unwrap();
        for sql in [
            "UPDATE scopes SET discovery_stopped=1",
            "UPDATE bindings SET last_write_id='incomplete-receipt'",
            "UPDATE bindings SET session_id='A'",
            "INSERT INTO bindings SELECT 'duplicate', scope_id, policy_id, boot_id, pid_namespace,
                pid, start_time, binding_revision, spec_json, phase, error_json, status_version,
                deployments_json, last_write_id, last_write_digest, last_write_result_json, container_identity, session_id FROM bindings",
            "DELETE FROM scopes",
        ] {
            let error = connection.execute(sql, []).expect_err("constraint violation");
            assert_eq!(error.sqlite_error_code(), Some(rusqlite::ErrorCode::ConstraintViolation));
        }
    }

    #[test]
    fn unknown_versions_and_nonempty_unversioned_databases_remain_untouched() {
        for original_version in [-1, 0, i64::try_from(MIGRATIONS.len() + 1).unwrap()] {
            let mut connection = Connection::open_in_memory().unwrap();
            connection
                .execute_batch(
                    "CREATE TABLE existing(value TEXT); INSERT INTO existing VALUES ('kept')",
                )
                .unwrap();
            connection
                .pragma_update(None, "user_version", original_version)
                .unwrap();
            assert!(matches!(
                apply_migrations(&mut connection, MIGRATIONS),
                Err(RepositoryError::Storage(StoreError::Incompatible))
            ));
            assert_eq!(version(&connection), original_version);
            assert_eq!(
                connection
                    .query_row("SELECT value FROM existing", [], |r| r.get::<_, String>(0))
                    .unwrap(),
                "kept"
            );
            assert_eq!(
                connection
                    .query_row("SELECT count(*) FROM sqlite_schema", [], |r| r
                        .get::<_, i64>(0))
                    .unwrap(),
                1
            );
        }
    }

    fn test_v1(transaction: &Transaction<'_>) -> Result<(), RepositoryError> {
        transaction.execute_batch(
            "CREATE TABLE sample(value TEXT); INSERT INTO sample VALUES ('original')",
        )?;
        Ok(())
    }

    fn test_v2(transaction: &Transaction<'_>) -> Result<(), RepositoryError> {
        transaction.execute_batch(
            "ALTER TABLE sample ADD COLUMN migrated INTEGER NOT NULL DEFAULT 0;
            UPDATE sample SET value='converted',migrated=1",
        )?;
        Ok(())
    }

    fn failing_v2(transaction: &Transaction<'_>) -> Result<(), RepositoryError> {
        test_v2(transaction)?;
        Err(StoreError::Io.into())
    }

    #[test]
    fn failed_upgrade_rolls_back_schema_data_and_version_before_retry() {
        let mut connection = Connection::open_in_memory().unwrap();
        apply_migrations(&mut connection, &[test_v1]).unwrap();
        assert!(matches!(
            apply_migrations(&mut connection, &[test_v1, failing_v2]),
            Err(RepositoryError::Storage(StoreError::Io))
        ));
        assert!(connection.is_autocommit());
        assert_eq!(version(&connection), 1);
        assert_eq!(
            connection
                .query_row("SELECT value FROM sample", [], |r| r.get::<_, String>(0))
                .unwrap(),
            "original"
        );
        assert!(connection.prepare("SELECT migrated FROM sample").is_err());
        apply_migrations(&mut connection, &[test_v1, test_v2]).unwrap();
        assert_eq!(version(&connection), 2);
        assert_eq!(
            connection
                .query_row("SELECT value,migrated FROM sample", [], |r| Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, i64>(1)?
                )))
                .unwrap(),
            ("converted".into(), 1)
        );
        // A second open must not rerun ALTER TABLE or any data conversion.
        apply_migrations(&mut connection, &[test_v1, test_v2]).unwrap();
        assert_eq!(version(&connection), 2);
    }
}
