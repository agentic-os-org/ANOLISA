//! Version-one generic policy snapshots and projection checks for every SQL read path.
use std::collections::BTreeSet;

use crate::RepositoryError;
use asc_foundation_types::{ResourceId, Revision};
use asc_pap::{Page, PapError};
use asc_policy_repository::{BindingIntentReceipt, BindingStateSnapshot, StoreError, WriteReceipt};
use asc_policy_types::{
    Validate,
    binding::{BindingLifecycle, BindingStatus, BindingView, PreparedBinding},
    policy::PreparedPolicy,
    process_discovery::ProcessIdentity,
    scope::{PreparedScope, ScopeSelector, ScopeStatus},
};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize, de::DeserializeOwned};

pub(crate) fn encode<T: Serialize + ?Sized>(value: &T) -> Result<String, RepositoryError> {
    serde_json::to_string(value).map_err(|_| StoreError::Invalid.into())
}
pub(crate) fn decode<T: DeserializeOwned>(value: &str) -> Result<T, RepositoryError> {
    serde_json::from_str(value).map_err(|_| StoreError::Corrupt.into())
}
pub(crate) fn phase(phase: BindingStatus) -> Result<String, RepositoryError> {
    Ok(encode(&phase)?.trim_matches('"').to_owned())
}
pub(crate) fn id(value: String) -> Result<ResourceId, RepositoryError> {
    ResourceId::new(value).map_err(|_| StoreError::Corrupt.into())
}
pub(crate) fn receipt(snapshot: &BindingStateSnapshot) -> BindingIntentReceipt {
    snapshot.into()
}

fn validate_saved_policies(policies: &[PreparedPolicy]) -> Result<(), RepositoryError> {
    let mut legacy = BTreeSet::new();
    for policy in policies {
        match asc_pap::validate_policy_snapshot(policy) {
            Ok(()) => {}
            Err(PapError::LegacyAgentType { .. }) => {
                legacy.insert((policy.policy_id.clone(), policy.revision));
            }
            Err(_) => return Err(StoreError::Corrupt.into()),
        }
    }
    if legacy.is_empty() {
        Ok(())
    } else {
        Err(RepositoryError::LegacyAgentType(legacy))
    }
}

#[derive(Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Assignment {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    generation: Option<u64>,
    selector: ScopeSelector,
    policy_snapshots: Vec<PreparedPolicy>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    owner_uid: Option<u32>,
    // Stored in the existing assignment envelope so old file rows and schema stay readable.
    // Missing values derive responsibility from pinned policies, never from live policy state.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    execution_pending: Option<bool>,
}
// A numeric Host selector must not follow a recycled ID after loss or reboot.
// The selector determines the format of the existing per-Scope pin column.
#[derive(Serialize, Deserialize, PartialEq, Eq)]
pub(crate) enum HostPin {
    Live(asc_policy_types::binding::CgroupIdentity),
    Retired,
}

pub(crate) struct ScopeRow {
    pub host_pin: Option<HostPin>,
    pub scope: PreparedScope,
    pub pin: Option<ProcessIdentity>,
    pub execution_pending: bool,
    pub discovery_stopped: bool,
    pub generation: Option<u64>,
}

pub(crate) fn read_scope(
    tx: &Transaction<'_>,
    key: &ResourceId,
) -> Result<Option<ScopeRow>, RepositoryError> {
    let row: Option<(String,String,Option<String>,bool)> = tx.query_row(
        "SELECT assignment_json,phase,pinned_process_json,discovery_stopped FROM scopes WHERE scope_id=?1", [key.as_str()],
        |r| Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?))).optional()?;
    row.map(|(assignment, phase, pin, stopped)| {
        let assignment: Assignment = decode(&assignment)?;
        let status = match phase.as_str() {
            "ACTIVE" => ScopeStatus::Active,
            "DELETING" => ScopeStatus::Deleting,
            _ => return Err(StoreError::Corrupt.into()),
        };
        let scope = PreparedScope {
            scope_id: key.clone(),
            selector: assignment.selector,
            policy_snapshots: assignment.policy_snapshots,
            owner_uid: assignment.owner_uid,
            status,
        };
        if (scope.automatic_backend().is_some()
            || matches!(
                scope.selector,
                ScopeSelector::KubernetesContainerCgroup { .. }
            ))
            != assignment.generation.is_some()
            || assignment.generation == Some(0)
        {
            return Err(StoreError::Corrupt.into());
        }
        scope.validate().map_err(|_| StoreError::Corrupt)?;
        validate_saved_policies(&scope.policy_snapshots)?;
        let execution_pending = assignment
            .execution_pending
            .unwrap_or_else(|| scope.uses_credentials());
        if (execution_pending && !scope.uses_credentials())
            || (!execution_pending && scope.uses_credentials() && status == ScopeStatus::Active)
        {
            return Err(StoreError::Corrupt.into());
        }
        let (host_pin, pin): (Option<HostPin>, Option<ProcessIdentity>) =
            if matches!(scope.selector, ScopeSelector::CgroupId { .. }) {
                (pin.map(|p| decode(&p)).transpose()?, None)
            } else {
                (None, pin.map(|p| decode(&p)).transpose()?)
            };
        if let Some(HostPin::Live(identity)) = &host_pin {
            asc_policy_types::binding::BindingScope {
                scope_id: scope.scope_id.clone(),
                selector: scope.selector.clone(),
                instance: asc_policy_types::binding::BindingInstance::Cgroup(identity.clone()),
                session_id: None,
            }
            .validate()
            .map_err(|_| StoreError::Corrupt)?;
        }
        if let Some(pin) = &pin {
            asc_policy_types::binding::BindingScope {
                scope_id: scope.scope_id.clone(),
                selector: scope.selector.clone(),
                instance: asc_policy_types::binding::BindingInstance::Process(pin.clone()),
                session_id: None,
            }
            .validate()
            .map_err(|_| StoreError::Corrupt)?;
            if !matches!(scope.selector,ScopeSelector::Pid{pid} if pid==pin.pid) {
                return Err(StoreError::Corrupt.into());
            }
        }
        if stopped && status != ScopeStatus::Deleting {
            return Err(StoreError::Corrupt.into());
        }
        Ok(ScopeRow {
            host_pin,
            scope,
            pin,
            execution_pending,
            discovery_stopped: stopped,
            generation: assignment.generation,
        })
    })
    .transpose()
}

pub(crate) fn insert_scope(
    tx: &Transaction<'_>,
    scope: &PreparedScope,
) -> Result<(), RepositoryError> {
    let assignment = Assignment {
        generation: scope.automatic_backend().is_some().then_some(1),
        selector: scope.selector.clone(),
        policy_snapshots: scope.policy_snapshots.clone(),
        owner_uid: scope.owner_uid,
        execution_pending: scope.uses_credentials().then_some(true),
    };
    tx.execute(
        "INSERT INTO scopes(scope_id,assignment_json,phase) VALUES (?1,?2,'ACTIVE')",
        params![scope.scope_id.as_str(), encode(&assignment)?],
    )?;
    Ok(())
}

pub(crate) fn replace_scope_assignment(
    tx: &Transaction<'_>,
    scope: &PreparedScope,
    generation: u64,
) -> Result<(), RepositoryError> {
    let assignment = Assignment {
        generation: Some(generation),
        selector: scope.selector.clone(),
        policy_snapshots: scope.policy_snapshots.clone(),
        owner_uid: scope.owner_uid,
        execution_pending: scope.uses_credentials().then_some(true),
    };
    tx.execute(
        "UPDATE scopes SET assignment_json=?2 WHERE scope_id=?1 AND phase='ACTIVE'",
        params![scope.scope_id.as_str(), encode(&assignment)?],
    )?;
    Ok(())
}

pub(crate) fn confirm_scope_execution(
    tx: &Transaction<'_>,
    key: &ResourceId,
) -> Result<(), RepositoryError> {
    let Some(scope) = read_scope(tx, key)? else {
        return Ok(());
    };
    if scope.scope.status != ScopeStatus::Deleting
        || !scope.discovery_stopped
        || !binding_ids(tx, key)?.is_empty()
    {
        return Err(PapError::Conflict.into());
    }
    let assignment = Assignment {
        generation: scope.generation,
        selector: scope.scope.selector,
        policy_snapshots: scope.scope.policy_snapshots,
        owner_uid: scope.scope.owner_uid,
        execution_pending: Some(false),
    };
    tx.execute(
        "UPDATE scopes SET assignment_json=?2 WHERE scope_id=?1",
        params![key.as_str(), encode(&assignment)?],
    )?;
    finalize_scope(tx, key)
}

pub(crate) fn finalize_scope(
    tx: &Transaction<'_>,
    key: &ResourceId,
) -> Result<(), RepositoryError> {
    if read_scope(tx, key)?.is_some_and(|scope| scope.execution_pending) {
        return Ok(());
    }
    tx.execute(
        "DELETE FROM scopes WHERE scope_id=?1 AND phase='DELETING'
         AND discovery_stopped=1 AND NOT EXISTS (SELECT 1 FROM bindings WHERE scope_id=?1)",
        [key.as_str()],
    )?;
    Ok(())
}

pub(crate) fn read_policy(
    tx: &Transaction<'_>,
    key: &ResourceId,
) -> Result<Option<asc_pap::PolicyRevisionState>, RepositoryError> {
    let row: Option<(u32, Option<String>)> = tx
        .query_row(
            "SELECT last_allocated_revision,current_json FROM policies WHERE policy_id=?1",
            [key.as_str()],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    row.map(|(head, current)| {
        let last_allocated_revision = Revision::new(head).map_err(|_| StoreError::Corrupt)?;
        let current: Option<PreparedPolicy> = current.map(|v| decode(&v)).transpose()?;
        if let Some(policy) = &current {
            if policy.policy_id != *key || policy.revision != last_allocated_revision {
                return Err(StoreError::Corrupt.into());
            }
            validate_saved_policies(std::slice::from_ref(policy))?;
        }
        Ok(asc_pap::PolicyRevisionState {
            last_allocated_revision,
            current,
        })
    })
    .transpose()
}

// V2 rows contain only the responsibility array. They remain readable until next written.
#[derive(Deserialize)]
#[serde(untagged)]
enum SavedDeployments {
    Current(DeploymentDetails),
    Legacy(Vec<asc_policy_repository::Deployment>),
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct DeploymentDetails {
    targets: Vec<asc_policy_repository::Deployment>,
    results: Vec<asc_policy_types::binding::DeploymentStatus>,
}

pub(crate) fn read_binding(
    tx: &Transaction<'_>,
    key: &ResourceId,
) -> Result<Option<BindingStateSnapshot>, RepositoryError> {
    let mut query = tx.prepare(
        "SELECT spec_json,phase,error_json,status_version,deployments_json,scope_id,
         policy_id,boot_id,pid_namespace,pid,start_time,binding_revision,container_identity,session_id
         FROM bindings WHERE binding_id=?1",
    )?;
    let mut rows = query.query([key.as_str()])?;
    let Some(row) = rows.next()? else {
        return Ok(None);
    };
    let spec: PreparedBinding = decode(&row.get::<_, String>(0)?)?;
    let details = match decode(&row.get::<_, String>(4)?)? {
        SavedDeployments::Current(details) => details,
        SavedDeployments::Legacy(targets) => DeploymentDetails {
            targets,
            results: Vec::new(),
        },
    };
    let status = BindingLifecycle {
        deployments: details.results,
        phase: decode(&format!("\"{}\"", row.get::<_, String>(1)?))?,
        error: row
            .get::<_, Option<String>>(2)?
            .map(|v| decode(&v))
            .transpose()?,
    };
    let snapshot = BindingStateSnapshot {
        binding: BindingView { spec, status },
        status_version: row.get(3)?,
        deployments: details.targets,
    };
    snapshot
        .binding
        .validate()
        .map_err(|_| StoreError::Corrupt)?;
    let spec = &snapshot.binding.spec;
    validate_saved_policies(std::slice::from_ref(&spec.policy))?;
    let process = spec.scope.instance.process();
    let container = container_identity(&spec.scope.instance);
    let boot = process
        .map(|p| p.boot_id.as_str())
        .or_else(|| container.map(|c| c.boot_id.as_str()));
    if spec.binding_id != *key
        || snapshot.status_version < 1
        || spec.scope.scope_id.as_str() != row.get::<_, String>(5)?
        || spec.policy.policy_id.as_str() != row.get::<_, String>(6)?
        || boot != Some(row.get::<_, String>(7)?.as_str())
        || process.map(|p| &p.pid_namespace) != row.get::<_, Option<String>>(8)?.as_ref()
        || process.map(|p| p.pid) != row.get::<_, Option<u32>>(9)?
        || process.map(|p| p.start_time.to_string()) != row.get::<_, Option<String>>(10)?
        || container.map(encode).transpose()? != row.get::<_, Option<String>>(12)?
        || spec.scope.session_id != row.get::<_, Option<String>>(13)?
        || spec.binding_revision.get() != row.get::<_, u32>(11)?
    {
        return Err(StoreError::Corrupt.into());
    }
    validate_targets(&snapshot.deployments, 32)?;
    Ok(Some(snapshot))
}

pub(super) fn validate_targets(
    targets: &[asc_policy_repository::Deployment],
    limit: usize,
) -> Result<(), RepositoryError> {
    if targets.len() > limit || encode(targets)?.len() > 1024 * 1024 {
        return Err(StoreError::Corrupt.into());
    }
    for (i, d) in targets.iter().enumerate() {
        if d.presence == asc_policy_types::target::Presence::Absent
            || targets[..i]
                .iter()
                .any(|p| p.target.same_identity(&d.target))
        {
            return Err(StoreError::Corrupt.into());
        }
    }
    Ok(())
}

fn container_identity(
    instance: &asc_policy_types::binding::BindingInstance,
) -> Option<&asc_policy_types::binding::CgroupIdentity> {
    match instance {
        asc_policy_types::binding::BindingInstance::Cgroup(c) => Some(c),
        asc_policy_types::binding::BindingInstance::Process(_) => None,
    }
}
pub(crate) fn save_binding(
    tx: &Transaction<'_>,
    snapshot: &BindingStateSnapshot,
) -> Result<(), RepositoryError> {
    let b = &snapshot.binding;
    let s = &b.spec;
    let p = s.scope.instance.process();
    let c = container_identity(&s.scope.instance);
    tx.execute(
        "INSERT INTO bindings(binding_id,scope_id,policy_id,boot_id,pid_namespace,pid,start_time,
         binding_revision,spec_json,phase,error_json,status_version,deployments_json,container_identity,session_id)
         VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14,?15)
         ON CONFLICT(binding_id) DO UPDATE SET
         scope_id=excluded.scope_id,policy_id=excluded.policy_id,boot_id=excluded.boot_id,
         pid_namespace=excluded.pid_namespace,pid=excluded.pid,start_time=excluded.start_time,container_identity=excluded.container_identity,
         session_id=excluded.session_id,
         binding_revision=excluded.binding_revision,spec_json=excluded.spec_json,
         phase=excluded.phase,error_json=excluded.error_json,
         status_version=excluded.status_version,deployments_json=excluded.deployments_json",
        params![
            s.binding_id.as_str(),
            s.scope.scope_id.as_str(),
            s.policy.policy_id.as_str(),
            p.map(|p|&p.boot_id).or_else(||c.map(|c|&c.boot_id)),
            p.map(|p|&p.pid_namespace),
            p.map(|p|p.pid),
            p.map(|p|p.start_time.to_string()),
            s.binding_revision.get(),
            encode(s)?,
            phase(b.status.phase)?,
            b.status.error.as_ref().map(encode).transpose()?,
            snapshot.status_version,
            encode(&DeploymentDetails {
                targets: snapshot.deployments.clone(),
                results: b.status.deployments.clone()
            })?,
            c.map(encode).transpose()?,
            s.scope.session_id,
        ],
    )?;
    Ok(())
}

pub(crate) fn change_status(
    snapshot: &mut BindingStateSnapshot,
    status: BindingLifecycle,
) -> Result<(), RepositoryError> {
    if snapshot.binding.status != status {
        snapshot.status_version = snapshot
            .status_version
            .checked_add(1)
            .ok_or(StoreError::Invalid)?;
        snapshot.binding.status = status;
    }
    Ok(())
}

pub(crate) fn binding_ids(
    tx: &Transaction<'_>,
    scope: &ResourceId,
) -> Result<Vec<ResourceId>, RepositoryError> {
    let keys: Vec<String> = tx
        .prepare("SELECT binding_id FROM bindings WHERE scope_id=?1 ORDER BY binding_id")?
        .query_map([scope.as_str()], |r| r.get(0))?
        .collect::<Result<_, _>>()?;
    keys.into_iter().map(id).collect()
}

pub(crate) fn page<T: Serialize>(
    total: u64,
    items: impl IntoIterator<Item = Result<T, RepositoryError>>,
) -> Result<Page<T>, RepositoryError> {
    let mut selected = Vec::new();
    let mut bytes = 0;
    for item in items {
        let item = item?;
        let size = encode(&item)?.len() + 1;
        if bytes + size > 3 * 1024 * 1024 {
            if selected.is_empty() {
                return Err(PapError::Persistence.into());
            }
            break;
        }
        bytes += size;
        selected.push(item);
    }
    Ok(Page {
        total,
        items: selected,
    })
}

pub(crate) fn validate_records(tx: &Transaction<'_>) -> Result<(), RepositoryError> {
    crate::pap::read_policy_generation(tx)?;
    let mut legacy = BTreeSet::new();
    for (table, key) in [
        ("policies", "policy_id"),
        ("scopes", "scope_id"),
        ("bindings", "binding_id"),
    ] {
        let mut cursor = String::new();
        loop {
            let keys: Vec<String> = tx
                .prepare(&format!(
                    "SELECT {key} FROM {table} WHERE {key}>?1 ORDER BY {key} LIMIT 128"
                ))?
                .query_map([&cursor], |r| r.get(0))?
                .collect::<Result<_, _>>()?;
            if keys.is_empty() {
                break;
            }
            for key in &keys {
                let key = id(key.clone())?;
                let result = match table {
                    "policies" => read_policy(tx, &key).map(|_| ()),
                    "scopes" => read_scope(tx, &key).map(|_| ()),
                    _ => read_binding(tx, &key).map(|_| ()),
                };
                match result {
                    Err(RepositoryError::LegacyAgentType(policies)) => legacy.extend(policies),
                    other => other?,
                }
            }
            cursor = keys.last().cloned().ok_or(StoreError::Corrupt)?;
        }
    }
    let mut receipts=tx.prepare("SELECT last_write_id,last_write_digest,last_write_result_json FROM bindings WHERE last_write_id IS NOT NULL")?;
    let mut rows = receipts.query([])?;
    while let Some(row) = rows.next()? {
        uuid::Uuid::parse_str(&row.get::<_, String>(0)?).map_err(|_| StoreError::Corrupt)?;
        if row.get::<_, Vec<u8>>(1)?.len() != 32 {
            return Err(StoreError::Corrupt.into());
        }
        let receipt: WriteReceipt = decode(&row.get::<_, String>(2)?)?;
        if receipt.status_version.is_none_or(|v| v < 1) {
            return Err(StoreError::Corrupt.into());
        }
    }
    if legacy.is_empty() {
        crate::cgroup::validate(tx)
    } else {
        Err(RepositoryError::LegacyAgentType(legacy))
    }
}
