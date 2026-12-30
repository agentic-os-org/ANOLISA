//! Atomic reconcile writes and bounded catalog reads.
use crate::{
    RepositoryError, SqlitePolicyRepository,
    records::{decode, encode, finalize_scope, id, read_binding, read_scope, save_binding},
};
use asc_foundation_types::{ResourceId, Revision};
use asc_policy_repository::{
    BindingReconcileCatalog, BindingStateRepository, BindingStateSnapshot, BindingStateWrite,
    ReconcileCandidate, StoreError, WriteReceipt, WriteResult, apply_binding_write, write_digest,
};
use rusqlite::{OptionalExtension, params};

impl SqlitePolicyRepository {
    /// Select process Bindings in a single read transaction. The caller verifies
    /// the live ancestor identities and the enforcer's deployed target IDs.
    ///
    /// # Errors
    /// Returns storage or validation failures without partial results.
    pub fn process_diagnostic_candidates(
        &self,
        lineage: &[asc_policy_types::process_discovery::ProcessIdentity],
    ) -> Result<Vec<BindingStateSnapshot>, StoreError> {
        self.access(false, |tx| {
            // A pending or failed withdrawal can still be enforced. Keep live
            // Scope candidates with recorded targets in either storage format.
            let mut query = tx.prepare(
                "SELECT binding_id FROM bindings JOIN scopes USING (scope_id)
                 WHERE (boot_id,pid_namespace,pid,start_time) IN (
                    SELECT json_extract(value,'$.bootId'),json_extract(value,'$.pidNamespace'),
                           json_extract(value,'$.pid'),CAST(json_extract(value,'$.startTime') AS TEXT)
                    FROM json_each(?1))
                   AND scopes.phase='ACTIVE'
                   AND coalesce(json_array_length(deployments_json,'$.targets'),
                                json_array_length(deployments_json)) > 0
                 ORDER BY binding_id LIMIT 17",
            )?;
            let mut candidates = vec![];
            for row in query.query_map([encode(&lineage)?], |row| row.get::<_, String>(0))? {
                if candidates.len() == 16 {
                    // An incomplete set cannot establish a unique match.
                    return Ok(vec![]);
                }
                let snapshot = read_binding(tx, &id(row?)?)?.ok_or(StoreError::Corrupt)?;
                if read_scope(tx, &snapshot.binding.spec.scope.scope_id)?
                    .is_some_and(|s| s.scope.status == asc_policy_types::scope::ScopeStatus::Active)
                {
                    candidates.push(snapshot);
                }
            }
            Ok(candidates)
        })
        .map_err(RepositoryError::store)
    }
}

impl BindingStateRepository for SqlitePolicyRepository {
    fn cgroup_attempt(
        self: std::sync::Arc<Self>,
        id: &ResourceId,
    ) -> Result<Option<asc_policy_repository::CgroupAttempt>, StoreError> {
        crate::cgroup::open(self, id)
    }

    fn check_writable(&self) -> Result<(), StoreError> {
        self.check_storage().map_err(RepositoryError::store)
    }
    fn archived_cedar_source(
        &self,
        id: &ResourceId,
        revision: Revision,
    ) -> Result<Option<asc_policy_types::cedar::CedarPolicySource>, StoreError> {
        self.access(false, |tx| {
            let source: Option<String> = tx
                .query_row(
                    "SELECT json_extract(source_json,'$.content') FROM cedar_source_history
                 WHERE policy_id=?1 AND revision=?2",
                    params![id.as_str(), revision.get()],
                    |row| row.get(0),
                )
                .optional()?;
            source.as_deref().map(decode).transpose()
        })
        .map_err(RepositoryError::store)
    }
    fn get_binding_state(
        &self,
        id: &ResourceId,
    ) -> Result<Option<BindingStateSnapshot>, StoreError> {
        self.access(false, |tx| read_binding(tx, id))
            .map_err(RepositoryError::store)
    }
    #[tracing::instrument(skip_all, name = "policy.repository.cas", fields(
        binding_id = %expected.binding.spec.binding_id,
        scope_id = %expected.binding.spec.scope.scope_id,
        expected_version = expected.status_version,
    ))]
    fn compare_exchange_binding_state(
        &self,
        expected: &BindingStateSnapshot,
        write: &BindingStateWrite,
    ) -> Result<WriteResult, StoreError> {
        let result = self
            .access(true, |tx| {
                let key = &expected.binding.spec.binding_id;
                let digest = write_digest(expected, write)?;
                let previous: Option<(Vec<u8>, String)> = tx
                    .query_row(
                        "SELECT last_write_digest,last_write_result_json FROM bindings
                 WHERE binding_id=?1 AND last_write_id=?2",
                        params![key.as_str(), write.write_id.to_string()],
                        |r| Ok((r.get(0)?, r.get(1)?)),
                    )
                    .optional()?;
                if let Some((previous_digest, result)) = previous {
                    if previous_digest != digest {
                        return Err(StoreError::Invalid.into());
                    }
                    return Ok(WriteResult::AlreadyApplied(decode(&result)?));
                }
                let Some(current) = read_binding(tx, key)? else {
                    return Ok(if write.next.is_none() {
                        WriteResult::AlreadyApplied(WriteReceipt {
                            status_version: None,
                            status_applied: true,
                        })
                    } else {
                        WriteResult::Conflict
                    });
                };
                // Parent deletion fences new Apply claims before discovery finishes retiring children.
                if current.binding.status.phase
                    == asc_policy_types::binding::BindingStatus::PendingApply
                    && write
                        .next
                        .as_ref()
                        .and_then(|patch| patch.status.as_ref())
                        .is_some_and(|status| {
                            status.phase == asc_policy_types::binding::BindingStatus::Applying
                        })
                    && read_scope(tx, &current.binding.spec.scope.scope_id)?.is_none_or(|scope| {
                        scope.scope.status != asc_policy_types::scope::ScopeStatus::Active
                    })
                {
                    return Ok(WriteResult::Conflict);
                }
                let (next, result) = apply_binding_write(&current, expected, write)?;
                let WriteResult::Applied(receipt) = result else {
                    return Ok(result);
                };
                if let Some(next) = next {
                    save_binding(tx, &next)?;
                    #[cfg(feature = "fault-injection")]
                    fail::fail_point!("policy.sqlite.cas.state_saved");
                    tx.execute(
                        "UPDATE bindings SET last_write_id=?2,last_write_digest=?3,
                     last_write_result_json=?4 WHERE binding_id=?1",
                        params![
                            key.as_str(),
                            write.write_id.to_string(),
                            digest.as_slice(),
                            encode(&receipt)?
                        ],
                    )?;
                } else {
                    tx.execute("DELETE FROM bindings WHERE binding_id=?1", [key.as_str()])?;
                    #[cfg(feature = "fault-injection")]
                    fail::fail_point!("policy.sqlite.cas.binding_deleted");
                    finalize_scope(tx, &current.binding.spec.scope.scope_id)?;
                    #[cfg(feature = "fault-injection")]
                    fail::fail_point!("policy.sqlite.cas.scope_finalized");
                }
                Ok(result)
            })
            .map_err(RepositoryError::store);
        #[cfg(feature = "fault-injection")]
        fail::fail_point!("policy.sqlite.cas.after_transaction");
        tracing::debug!(
            target: "asc_observability::diagnostic",
            component = "policy_repository",
            binding_id = %expected.binding.spec.binding_id,
            scope_id = %expected.binding.spec.scope.scope_id,
            write_id = %write.write_id,
            expected_version = expected.status_version,
            expected_phase = ?expected.binding.status.phase,
            next_phase = ?write.next.as_ref().and_then(|patch| patch.status.as_ref().map(|status| status.phase)),
            deleting_record = write.next.is_none(),
            deployments = ?write.next.as_ref().and_then(|patch| patch.deployments.as_ref())
                .map(|deployments| deployments.iter()
                    .map(|deployment| (&deployment.target.route, &deployment.target.id, deployment.presence))
                    .collect::<Vec<_>>()),
            result = ?result,
            "binding CAS completed"
        );
        result
    }
}
impl BindingReconcileCatalog for SqlitePolicyRepository {
    fn scan_reconciliation(
        &self,
        after: Option<&ResourceId>,
        limit: usize,
    ) -> Result<Vec<ReconcileCandidate>, StoreError> {
        if limit == 0 || limit > 1000 {
            return Err(StoreError::Invalid);
        }
        self.access(false, |tx| {
            let rows: Vec<(String, String)> = tx
                .prepare(
                    "SELECT binding_id,phase FROM bindings WHERE (?1 IS NULL OR binding_id>?1)
                 ORDER BY binding_id LIMIT ?2",
                )?
                .query_map(params![after.map(ResourceId::as_str), limit], |r| {
                    Ok((r.get(0)?, r.get(1)?))
                })?
                .collect::<Result<_, _>>()?;
            rows.into_iter()
                .map(|(key, phase)| {
                    Ok(ReconcileCandidate {
                        id: id(key)?,
                        status: decode(&format!("\"{phase}\""))?,
                    })
                })
                .collect()
        })
        .map_err(RepositoryError::store)
    }
}
