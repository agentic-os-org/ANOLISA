//! Project one instance/session onto the ordinary PCP lifecycle. The queue
//! still addresses source Bindings. Only the installation owns target IDs.

use crate::{
    RepositoryError, SqlitePolicyRepository,
    records::{decode, encode, finalize_scope, id, read_binding, save_binding},
};
use asc_foundation_types::{ResourceId, Revision};
use asc_policy_repository::{
    BindingStateRepository, BindingStateSnapshot, BindingStateWrite, CgroupAttempt, Deployment,
    StoreError, WriteResult,
};
use asc_policy_types::{
    binding::{BindingInstance, BindingLifecycle, BindingStatus, PreparedBinding},
    target::{Failure, Presence},
};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use std::sync::{Arc, Mutex};

/// Survives retirement of the source that first installed the group. Never
/// derive the next generation from a remaining source's policy revision.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Installation {
    binding_id: ResourceId,
    policy_id: ResourceId,
    scope_id: ResourceId,
    revision: Revision,
    policy_revision: Revision,
    members: Vec<(ResourceId, Revision)>,
    targets: Vec<Deployment>,
}

// A persisted group can lag newer PAP revisions. Its active members must
// still belong to the exact instance and session that own the target ledger.
pub(super) fn validate(tx: &Transaction<'_>) -> Result<(), RepositoryError> {
    let mut query =
        tx.prepare("SELECT container_identity,session_id,deployment_json FROM cgroup_deployments")?;
    let mut rows = query.query([])?;
    while let Some(row) = rows.next()? {
        let instance: String = row.get(0)?;
        let session: String = row.get(1)?;
        let saved: Installation = decode(&row.get::<_, String>(2)?)?;
        crate::records::validate_targets(&saved.targets, CgroupAttempt::TARGET_LIMIT)?;
        let members = tx
            .prepare(
                "SELECT binding_id,binding_revision FROM bindings
             WHERE container_identity=?1 AND session_id IS NULLIF(?2,'')",
            )?
            .query_map(params![instance, session], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, u32>(1)?))
            })?
            .collect::<Result<std::collections::BTreeMap<_, _>, _>>()?;
        if members.is_empty()
            || saved.targets.iter().any(|t| t.revision > saved.revision)
            || saved
                .members
                .iter()
                .any(|(id, revision)| members.get(id.as_str()).is_none_or(|r| *r < revision.get()))
        {
            return Err(StoreError::Corrupt.into());
        }
    }
    Ok(())
}

fn retiring(status: BindingStatus) -> bool {
    matches!(
        status,
        BindingStatus::PendingDelete | BindingStatus::Deleting | BindingStatus::DeleteFailed
    )
}

struct Key {
    instance: String,
    session: Option<String>,
}

impl Key {
    fn load(&self, tx: &Transaction<'_>) -> Result<Snapshot, RepositoryError> {
        let mut query = tx.prepare(
            "SELECT binding_id FROM bindings WHERE container_identity=?1 AND session_id IS ?2
             ORDER BY binding_id",
        )?;
        let mut rows = Vec::new();
        for key in query.query_map(params![self.instance, self.session], |r| {
            r.get::<_, String>(0)
        })? {
            let row = read_binding(tx, &id(key?)?)?.ok_or(StoreError::Corrupt)?;
            rows.push(row);
        }
        let saved: Option<String> = tx
            .query_row(
                "SELECT deployment_json FROM cgroup_deployments
             WHERE container_identity=?1 AND session_id=COALESCE(?2,'')",
                params![self.instance, self.session],
                |r| r.get(0),
            )
            .optional()?;
        Ok(Snapshot {
            rows,
            saved: saved.as_deref().map(decode).transpose()?,
        })
    }
}

#[derive(PartialEq, Eq)]
struct Snapshot {
    rows: Vec<BindingStateSnapshot>,
    saved: Option<Installation>,
}

impl Snapshot {
    fn installation(&self, sources: &[PreparedBinding]) -> Result<Installation, StoreError> {
        let members: Vec<_> = sources
            .iter()
            .map(|s| (s.binding_id.clone(), s.binding_revision))
            .collect();
        let mut group = if let Some(group) = &self.saved {
            group.clone()
        } else {
            // Pre-upgrade clients could install one source and reject every
            // sibling before Apply. Never take over an ambiguous installation.
            let confirmed = |row: &&BindingStateSnapshot| {
                row.deployments.iter().any(|d| {
                    d.last_confirmed == Some(Presence::Present) || d.presence == Presence::Present
                })
            };
            let mut installed = self.rows.iter().filter(confirmed);
            let owner = installed
                .next()
                .or_else(|| self.rows.iter().find(|r| !r.deployments.is_empty()));
            if installed.next().is_some() {
                return Err(StoreError::Contended);
            }
            let first = self.rows.first().ok_or(StoreError::Invalid)?;
            let seed = owner.unwrap_or(first);
            let spec = &seed.binding.spec;
            let fresh = || {
                ResourceId::new(uuid::Uuid::new_v4().to_string()).map_err(|_| StoreError::Invalid)
            };
            let one = Revision::new(1).map_err(|_| StoreError::Invalid)?;
            if owner.is_none() {
                return Ok(Installation {
                    binding_id: fresh()?,
                    policy_id: fresh()?,
                    scope_id: spec.scope.scope_id.clone(),
                    revision: one,
                    policy_revision: one,
                    members,
                    targets: vec![],
                });
            }
            Installation {
                binding_id: spec.binding_id.clone(),
                policy_id: spec.policy.policy_id.clone(),
                scope_id: spec.scope.scope_id.clone(),
                revision: spec.binding_revision,
                policy_revision: spec.policy.revision,
                members: vec![(spec.binding_id.clone(), spec.binding_revision)],
                // Pre-upgrade conflicts may be requeued with their error
                // cleared. Retain every unconfirmed reference until the
                // client verifies absence, including those from siblings.
                targets: self
                    .rows
                    .iter()
                    .flat_map(|r| r.deployments.iter().cloned())
                    .map(|mut d| {
                        d.revision = spec.binding_revision;
                        d
                    })
                    .collect(),
            }
        };
        if group.members != members || (self.saved.is_none() && self.rows.len() > 1) {
            group.members = members;
            group.revision = group
                .revision
                .checked_next()
                .map_err(|_| StoreError::Invalid)?;
            group.policy_revision = group
                .policy_revision
                .checked_next()
                .map_err(|_| StoreError::Invalid)?;
        }
        Ok(group)
    }
}

struct Attempt {
    expected: Snapshot,
    installation: Installation,
    record: BindingStateSnapshot,
}

struct View {
    db: Arc<SqlitePolicyRepository>,
    key: Key,
    attempt: Mutex<Option<Attempt>>,
}

pub(super) fn open(
    db: Arc<SqlitePolicyRepository>,
    trigger: &ResourceId,
) -> Result<Option<CgroupAttempt>, StoreError> {
    let Some(trigger) = db.get_binding_state(trigger)? else {
        return Ok(None);
    };
    let scope = &trigger.binding.spec.scope;
    let BindingInstance::Cgroup(instance) = &scope.instance else {
        return Err(StoreError::Invalid);
    };
    let key = Key {
        instance: encode(instance).map_err(RepositoryError::store)?,
        session: scope.session_id.clone(),
    };
    let expected = db
        .access(false, |tx| key.load(tx))
        .map_err(RepositoryError::store)?;
    // PAP fences an old revision before discovery has materialized its
    // replacement. A sibling's deletion must never bring that revision back.
    if expected.rows.iter().any(|r| {
        !retiring(r.binding.status.phase)
            && r.binding
                .status
                .error
                .as_ref()
                .is_some_and(|e| e.code == Failure::FILE_REVISION_SUPERSEDED)
    }) {
        return Err(StoreError::Contended);
    }
    if !expected.rows.contains(&trigger)
        || !matches!(
            trigger.binding.status.phase,
            BindingStatus::PendingApply
                | BindingStatus::PendingDelete
                | BindingStatus::Applying
                | BindingStatus::Deleting
        )
    {
        return Ok(None);
    }
    let sources: Vec<_> = expected
        .rows
        .iter()
        .filter(|r| !retiring(r.binding.status.phase))
        .map(|r| r.binding.spec.clone())
        .collect();
    let installation = expected.installation(&sources)?;
    // Never persist an oversized legacy ledger that the next startup cannot read.
    if expected.saved.is_none() {
        crate::records::validate_targets(&installation.targets, CgroupAttempt::TARGET_LIMIT)
            .map_err(|_| StoreError::Invalid)?;
    }
    let mut record = trigger;
    // Only the adapter receives the group identity. Each Cedar projection
    // below the adapter still uses its original, independently pinned source.
    let spec = &mut record.binding.spec;
    spec.binding_id.clone_from(&installation.binding_id);
    spec.binding_revision = installation.revision;
    spec.scope.scope_id.clone_from(&installation.scope_id);
    spec.policy.policy_id.clone_from(&installation.policy_id);
    spec.policy.revision = installation.policy_revision;
    record.deployments.clone_from(&installation.targets);
    record.binding.status.phase = if sources.is_empty() {
        BindingStatus::PendingDelete
    } else {
        BindingStatus::PendingApply
    };
    Ok(Some(CgroupAttempt {
        id: installation.binding_id.clone(),
        sources,
        repository: Arc::new(View {
            db,
            key,
            attempt: Mutex::new(Some(Attempt {
                expected,
                installation,
                record,
            })),
        }),
    }))
}

impl BindingStateRepository for View {
    fn check_writable(&self) -> Result<(), StoreError> {
        self.db.check_writable()
    }

    fn get_binding_state(
        &self,
        id: &ResourceId,
    ) -> Result<Option<BindingStateSnapshot>, StoreError> {
        let guard = self.attempt.lock().map_err(|_| StoreError::Unavailable)?;
        Ok(guard
            .as_ref()
            .filter(|a| &a.record.binding.spec.binding_id == id)
            .map(|a| a.record.clone()))
    }

    fn compare_exchange_binding_state(
        &self,
        expected: &BindingStateSnapshot,
        write: &BindingStateWrite,
    ) -> Result<WriteResult, StoreError> {
        let mut guard = self.attempt.lock().map_err(|_| StoreError::Unavailable)?;
        let Some(attempt) = guard.as_mut() else {
            return Ok(WriteResult::Conflict);
        };
        let (next, result) = CgroupAttempt::apply_write(&attempt.record, expected, write)?;
        if result == WriteResult::Conflict {
            return Ok(result);
        }
        let updated = self
            .db
            .access(true, |tx| {
                // A membership change, including a new arrival, fences the entire
                // result. Targets registered before I/O remain durable for replay.
                let current = self.key.load(tx)?;
                if current != attempt.expected {
                    return Ok(None);
                }
                let deleting: bool = tx.query_row(
                    "SELECT EXISTS (SELECT 1 FROM bindings b JOIN scopes s USING(scope_id)
                     WHERE b.container_identity=?1 AND b.session_id IS ?2 AND s.phase!='ACTIVE'
                       AND b.phase NOT IN ('PENDING_DELETE','DELETING','DELETE_FAILED'))",
                    params![self.key.instance, self.key.session],
                    |r| r.get(0),
                )?;
                if deleting {
                    return Ok(None);
                }
                self.persist(tx, current, &attempt.installation, next.as_ref())
                    .map(Some)
            })
            .map_err(RepositoryError::store)?;
        let Some(updated) = updated else {
            *guard = None;
            return Ok(WriteResult::Conflict);
        };
        if let Some(next) = next {
            attempt.record = next;
            attempt.expected = updated;
        } else {
            *guard = None;
        }
        Ok(result)
    }
}

impl View {
    fn persist(
        &self,
        tx: &Transaction<'_>,
        current: Snapshot,
        installation: &Installation,
        next: Option<&BindingStateSnapshot>,
    ) -> Result<Snapshot, RepositoryError> {
        let mut rows = Vec::new();
        for mut row in current.rows {
            let retiring = retiring(row.binding.status.phase);
            if next.is_none() && !retiring {
                return Err(StoreError::Invalid.into());
            }
            if let Some(group) = next
                && !(retiring
                    && (group.binding.status.phase == BindingStatus::Ready
                        || (group.binding.status.phase == BindingStatus::ApplyFailed
                            && group.deployments.is_empty())))
            {
                let status = member_status(&group.binding.status, retiring, &row.binding.spec);
                // PCP versions lifecycle changes, not per-route progress.
                if row.binding.status.phase != status.phase
                    || row.binding.status.error != status.error
                {
                    row.status_version = row
                        .status_version
                        .checked_add(1)
                        .ok_or(StoreError::Invalid)?;
                }
                row.binding.status = status;
                // The shared target ledger is authoritative, even when a
                // failed replacement leaves a previous installation in place.
                row.deployments.clear();
                if group.binding.status.phase == BindingStatus::Ready {
                    row.deployments.clone_from(&group.deployments);
                    for target in &mut row.deployments {
                        target.revision = row.binding.spec.binding_revision;
                    }
                }
                save_binding(tx, &row)?;
                rows.push(row);
            } else {
                tx.execute(
                    "DELETE FROM bindings WHERE binding_id=?1",
                    [row.binding.spec.binding_id.as_str()],
                )?;
                finalize_scope(tx, &row.binding.spec.scope.scope_id)?;
            }
        }
        let saved = if let Some(group) = next {
            let mut saved = installation.clone();
            saved.targets.clone_from(&group.deployments);
            tx.execute(
                "INSERT INTO cgroup_deployments VALUES (?1,COALESCE(?2,''),?3)
                 ON CONFLICT(container_identity,session_id) DO UPDATE SET deployment_json=excluded.deployment_json",
                params![self.key.instance, self.key.session, encode(&saved)?],
            )?;
            Some(saved)
        } else {
            tx.execute("DELETE FROM cgroup_deployments WHERE container_identity=?1 AND session_id=COALESCE(?2,'')",
                params![self.key.instance, self.key.session])?;
            None
        };
        Ok(Snapshot { rows, saved })
    }
}

fn member_status(
    status: &BindingLifecycle,
    retiring: bool,
    source: &PreparedBinding,
) -> BindingLifecycle {
    let mut result = status.clone();
    if retiring {
        result.phase = match status.phase {
            BindingStatus::Applying => BindingStatus::Deleting,
            BindingStatus::PendingApply => BindingStatus::PendingDelete,
            BindingStatus::ApplyFailed => BindingStatus::DeleteFailed,
            phase => phase,
        };
    }
    // Statement IDs belong to a source policy, not the combined payload.
    for route in &mut result.deployments {
        if matches!(
            route.translate,
            Some(asc_policy_types::binding::TranslateStatus::Partial { .. })
        ) {
            use asc_policy_types::binding::TranslateStatus;
            let skipped = source
                .policy
                .deployment
                .as_ref()
                .map(|s| s.skipped.clone())
                .unwrap_or_default();
            route.translate = Some(if skipped.is_empty() {
                TranslateStatus::Succeeded
            } else {
                TranslateStatus::Partial { skipped }
            });
        }
    }
    result
}
