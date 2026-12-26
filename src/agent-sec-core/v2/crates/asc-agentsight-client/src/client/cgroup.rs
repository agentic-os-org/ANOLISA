//! Only registrations confirmed against the selected cgroup may enter the enforcer's generation space.

mod session;
mod wire;

use std::path::PathBuf;

use asc_agentsight_protocol::{
    AGENTSIGHT_CGROUP_BINDING_PLAN_SCHEMA_VERSION, AGENTSIGHT_SESSION_BINDING_PLAN_SCHEMA_VERSION,
    FileProtectionPolicy, FileProtectionTargetKind,
};
use asc_policy_target_contracts::TargetDeploymentClient;
use asc_policy_types::Validate;
use asc_policy_types::binding::{CgroupAttributes, CgroupIdentity, valid_session_id};
use asc_policy_types::target::{
    DeploymentReport, Failure, FailureKind, Observation, PreparedApply, Presence,
    TargetBindingPlan, TargetRef,
};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

use super::{
    AgentSightScopePlan, AgentSightSourceBinding, FILE_PROTECTION_POLICY_MEDIA_TYPE, file_policy,
    parse_plan,
    reconciliation::{digest, failure},
    target_binding_id,
};
use wire::{
    AdditionalAttributes, CoverageMode, KubernetesIdentity, Operation, Reply, State, Status,
    Target, TargetIdentity,
};

/// Private enforcer route. Never use the server's PID endpoint for these references.
pub const CGROUP_ROUTE: &str = "agentsight-cgroup";
/// Default private socket shared only with the enforcer.
pub const DEFAULT_ENFORCER_SOCKET: &str = "/run/agentsight/enforcer.sock";
const PREPARED: &str = "agentsight.cgroup.apply.v2";

/// Evidence obtained while verifying the exact target cgroup.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum CgroupRegistration {
    /// The enforcer resolves a trusted directory and supplies the root level.
    Directory,
    /// The probe read the container ID and its depth from the same kernel object.
    Observed {
        /// Absolute cgroup depth within the observed hierarchy.
        root_level: u32,
    },
}

/// A resolver rechecks kernel identity and any deployment constraints before application.
pub struct CgroupClient {
    socket: PathBuf,
    resolve: fn(&CgroupIdentity) -> std::io::Result<Option<CgroupRegistration>>,
}

/// Persist a stable lookup key before registration. Registration and generation
/// belong to Sight and must be recovered from its records after a lost response.
#[derive(Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Cleanup {
    schema_version: u16,
    endpoint: PathBuf,
    source: AgentSightSourceBinding,
    instance: CgroupIdentity,
    // Keep old target references byte-identical, including on daemon recovery.
    #[serde(default, skip_serializing_if = "CoverageMode::is_full")]
    coverage_mode: CoverageMode,
    digest: String,
}

impl Cleanup {
    fn id(&self) -> Uuid {
        target_binding_id(&self.source.binding_id, self.source.binding_revision)
    }

    fn validate_target(instance: &CgroupIdentity, target: &Target) -> Result<(), Failure> {
        let identity_matches = match (&instance.attributes, &target.identity) {
            (CgroupAttributes::Host {}, TargetIdentity::Host {}) => true,
            (
                CgroupAttributes::Kubernetes {
                    pod_uid,
                    container_id,
                    ..
                },
                TargetIdentity::Observed {
                    additional_attributes:
                        AdditionalAttributes {
                            kubernetes: identity,
                        },
                }
                | TargetIdentity::Directory(identity),
            ) => &identity.pod_uid == pod_uid && &identity.container_id == container_id,
            _ => false,
        };
        if target.registration_id.is_nil()
            || target.kernel_boot_id.to_string() != instance.boot_id
            || !identity_matches
            || target.hierarchy != instance.hierarchy.into()
            || target.cgroup_id != instance.cgroup_id.to_string()
            || !target.include_descendants
            || !(1..4096).contains(&target.root_level)
            || target.file_view_generation == 0
        {
            return Err(reject("AGENTSIGHT_CGROUP_TARGET_MISMATCH"));
        }
        Ok(())
    }

    fn validate_status(&self, status: &Status) -> Result<(), Failure> {
        Self::validate_target(&self.instance, &status.target)?;
        if status.binding_id != self.id()
            || status.policy_id != self.source.policy_id.as_str()
            || status.policy_revision != self.source.policy_revision.get().to_string()
            || status.coverage_mode != self.coverage_mode
            || status.generation == 0
        {
            return Err(mismatch());
        }
        Ok(())
    }
}

struct Replacement<'a> {
    id: Uuid,
    target: &'a Target,
    generation: u32,
    records: &'a [Status],
}

impl Replacement<'_> {
    fn validate_prior(&self, status: &Status) -> Result<(), Failure> {
        // A partial cleanup may already have removed an intermediate successor
        // from SQLite. The pre-Apply history also includes the then-active
        // predecessor, validated by history() before the generation switch.
        let successor = status.superseded_by_binding_id;
        let replaced = status.state == State::Superseded
            && (successor == Some(self.id)
                || self.records.iter().any(|next| {
                    Some(next.binding_id) == successor
                        && next.target == status.target
                        && next.policy_id == status.policy_id
                        && next.generation > status.generation
                        && next.generation < self.generation
                        && (next.policy_committed
                            || matches!(next.state, State::Superseded | State::Detached))
                }));
        if &status.target != self.target
            || status.generation >= self.generation
            || self.records.iter().any(|prior| {
                prior.binding_id == status.binding_id
                    && (prior.generation != status.generation || prior.target != status.target)
            })
            || status.policy_committed
            || status.coverage_ready
            || !(status.state == State::Detached || replaced)
        {
            return Err(retry("AGENTSIGHT_PRIOR_BINDING_UNCONFIRMED"));
        }
        Ok(())
    }
}

impl CgroupClient {
    /// Use the deployment's private socket and trusted instance observer.
    /// Return `None` only for a confirmed mismatch. Observation failures are errors.
    pub fn new(
        socket: impl Into<PathBuf>,
        resolve: fn(&CgroupIdentity) -> std::io::Result<Option<CgroupRegistration>>,
    ) -> Self {
        Self {
            socket: socket.into(),
            resolve,
        }
    }

    fn current(&self, instance: &CgroupIdentity) -> Result<Option<CgroupRegistration>, Failure> {
        let current = (self.resolve)(instance)
            .map_err(|_| retry("AGENTSIGHT_CGROUP_IDENTITY_UNAVAILABLE"))?;
        if let Some(CgroupRegistration::Observed { root_level }) = current
            && !(1..4096).contains(&root_level)
        {
            return Err(reject("AGENTSIGHT_INVALID_CGROUP_LEVEL"));
        }
        Ok(current)
    }

    fn fence(&self, instance: &CgroupIdentity) -> Result<CgroupRegistration, Failure> {
        self.current(instance)?
            .ok_or_else(|| reject("AGENTSIGHT_CGROUP_IDENTITY_CHANGED"))
    }

    fn key(&self, target: &TargetRef) -> Result<Cleanup, Failure> {
        let invalid = || reject("AGENTSIGHT_INVALID_TARGET_REFERENCE");
        if target.route != CGROUP_ROUTE || target.cleanup.len() > 4096 {
            return Err(invalid());
        }
        let key: Cleanup = serde_json::from_slice(&target.cleanup).map_err(|_| invalid())?;
        if key.schema_version != 1
            || key.instance.validate().is_err()
            || key.id().to_string() != target.id
            || !self.socket.is_absolute()
        {
            return Err(invalid());
        }
        if key.endpoint != self.socket {
            return Err(reject("AGENTSIGHT_ENDPOINT_MISMATCH"));
        }
        Ok(key)
    }

    fn coverage_mode(
        &self,
        instance: &CgroupIdentity,
        policy: &FileProtectionPolicy,
    ) -> Result<CoverageMode, Failure> {
        let Reply::Capabilities(caps) = wire::call(&self.socket, &Operation::GetCapabilities)?
        else {
            return Err(mismatch());
        };
        if !caps.hierarchies.contains(&instance.hierarchy.into())
            || !caps.target_registration
            || !caps.file_resolution
            || !caps.kernel_enforcement
            || !caps.include_descendants
            || !caps.enforcer_restart_recovery
        {
            return Err(reject("AGENTSIGHT_CGROUP_UNSUPPORTED_ENVIRONMENT"));
        }
        // A single mode covers the whole revision. Delete-only policies
        // retain the default even when no read/write modes are advertised.
        let mut mode = CoverageMode::Full;
        for target in &policy.targets {
            let requested = target.protections;
            if requested.read && !caps.cgroup.read {
                return Err(reject("AGENTSIGHT_FILE_READ_PROTECTION_UNAVAILABLE"));
            }
            if requested.ordinary_write && !caps.cgroup.write {
                return Err(reject("AGENTSIGHT_ORDINARY_WRITE_PROTECTION_UNAVAILABLE"));
            }
            if requested.read || requested.ordinary_write {
                mode = CoverageMode::FileSyscalls;
            }
            let delete = match target.kind {
                FileProtectionTargetKind::ExactFile => caps.exact_file_delete_protection,
                FileProtectionTargetKind::DirectoryTree => caps.directory_tree_delete_protection,
            };
            if requested.delete && !(caps.cgroup.delete && delete) {
                return Err(reject("AGENTSIGHT_DELETE_PROTECTION_UNAVAILABLE"));
            }
        }
        if mode == CoverageMode::FileSyscalls && !caps.cgroup.coverage_modes.contains(&mode) {
            return Err(reject("AGENTSIGHT_FILE_SYSCALLS_UNAVAILABLE"));
        }
        Ok(mode)
    }

    fn register(
        &self,
        instance: &CgroupIdentity,
        registration: CgroupRegistration,
    ) -> Result<Target, Failure> {
        let operation = match registration {
            CgroupRegistration::Directory => Operation::RegisterCgroupTarget {
                kernel_boot_id: &instance.boot_id,
                hierarchy: instance.hierarchy.into(),
                cgroup_id: instance.cgroup_id.to_string(),
            },
            CgroupRegistration::Observed { root_level } => {
                Operation::RegisterObservedCgroupTarget {
                    kernel_boot_id: &instance.boot_id,
                    hierarchy: instance.hierarchy.into(),
                    cgroup_id: instance.cgroup_id.to_string(),
                    root_level,
                    additional_attributes: match &instance.attributes {
                        CgroupAttributes::Host {} => None,
                        CgroupAttributes::Kubernetes {
                            pod_uid,
                            container_id,
                            ..
                        } => Some(AdditionalAttributes {
                            kubernetes: KubernetesIdentity {
                                pod_uid: pod_uid.clone(),
                                container_id: container_id.clone(),
                            },
                        }),
                    },
                }
            }
        };
        // A v5 conflict identifies no owner. Only the retiring Binding may
        // recover its own registration from a verified status.
        let Reply::Registered(target) = wire::call(&self.socket, &operation)? else {
            return Err(mismatch());
        };
        Cleanup::validate_target(instance, &target)?;
        match (registration, &target.identity) {
            (CgroupRegistration::Directory, TargetIdentity::Directory(_)) => {}
            (
                CgroupRegistration::Observed { root_level },
                TargetIdentity::Observed { .. } | TargetIdentity::Host {},
            ) if target.root_level == root_level => {}
            _ => return Err(reject("AGENTSIGHT_CGROUP_TARGET_MISMATCH")),
        }
        Ok(target)
    }

    fn get(&self, key: &Cleanup) -> Result<Status, Failure> {
        let Reply::Binding(status) = wire::call(
            &self.socket,
            &Operation::GetBinding {
                binding_id: key.id(),
            },
        )?
        else {
            return Err(mismatch());
        };
        key.validate_status(&status)?;
        Ok(status)
    }

    fn deploy(&self, previous: &[TargetRef], prepared: &PreparedApply) -> DeploymentReport {
        let mut report = DeploymentReport {
            observations: Vec::new(),
            error: None,
        };
        let result = if prepared.format == session::FORMAT {
            if previous.is_empty() {
                self.install_session(prepared)
            } else {
                Err(reject("AGENTSIGHT_INVALID_PREVIOUS_TARGETS"))
            }
        } else {
            self.install(previous, prepared, &mut report)
        };
        report.observations.push(Observation {
            target: prepared.target.clone(),
            presence: match result {
                Ok(()) => Presence::Present,
                Err(error) => {
                    report.error = Some(error);
                    Presence::Unknown
                }
            },
        });
        report
    }

    fn install(
        &self,
        previous: &[TargetRef],
        prepared: &PreparedApply,
        report: &mut DeploymentReport,
    ) -> Result<(), Failure> {
        let key = self.key(&prepared.target)?;
        if prepared.format != PREPARED
            || prepared.content.len() > super::MAX_PLAN_BYTES
            || key.digest != policy_digest(key.coverage_mode, &prepared.content)
        {
            return Err(reject("AGENTSIGHT_INVALID_PREPARED"));
        }
        let policy: FileProtectionPolicy = serde_json::from_slice(&prepared.content)
            .map_err(|_| reject("AGENTSIGHT_INVALID_PREPARED"))?;
        let old = self.keys(previous)?;
        for prior in &old {
            if prior.instance != key.instance {
                return Err(reject("AGENTSIGHT_INVALID_PREVIOUS_TARGETS"));
            }
            if prior.source.binding_id != key.source.binding_id
                && prior.source.policy_id != key.source.policy_id
            {
                // A pre-aggregation conflict left a durable, unconfirmed
                // sibling reference. Only a verified absence may be folded
                // into this installation. Never take over a live sibling.
                match self.get(prior) {
                    Err(e) if e.code == "AGENTSIGHT_NOT_FOUND" => continue,
                    Err(e) => return Err(e),
                    Ok(_) => return Err(reject("AGENTSIGHT_CGROUP_BINDING_CONFLICT")),
                }
            }
            if prior.source.binding_id != key.source.binding_id
                || prior.source.binding_revision >= key.source.binding_revision
                || prior.source.scope_id != key.source.scope_id
                || prior.source.policy_id != key.source.policy_id
                || prior.source.policy_revision >= key.source.policy_revision
            {
                return Err(reject("AGENTSIGHT_INVALID_PREVIOUS_TARGETS"));
            }
        }
        let registration = self.fence(&key.instance)?;
        let target = self.register(&key.instance, registration)?;
        let Reply::Bindings(records) = wire::call(&self.socket, &Operation::ListBindings)? else {
            return Err(mismatch());
        };
        if old.iter().any(|prior| {
            prior.source.binding_id != key.source.binding_id
                && records.iter().any(|r| r.binding_id == prior.id())
        }) {
            return Err(reject("AGENTSIGHT_CGROUP_BINDING_CONFLICT"));
        }
        let requested = key.id();
        let (generation, installed) = history(&records, &target, &key, &old)?;
        let current_generation = if installed {
            generation
        } else {
            let next = generation
                .checked_add(1)
                .ok_or_else(|| reject("AGENTSIGHT_GENERATION_EXHAUSTED"))?;
            let current = self.current(&key.instance)?;
            if current != Some(registration) {
                // No Binding exists to drive later cleanup of a first
                // registration that became stale before Apply.
                if current.is_none() && generation == 0 {
                    self.release(target.registration_id)?;
                }
                return Err(reject("AGENTSIGHT_CGROUP_IDENTITY_CHANGED"));
            }
            let response = wire::call(
                &self.socket,
                &Operation::ApplyCgroupFilePolicy {
                    registration_id: target.registration_id,
                    binding_id: requested,
                    policy_id: key.source.policy_id.as_str(),
                    policy_revision: key.source.policy_revision.get().to_string(),
                    expected_generation: generation,
                    policy_mode: "enforce",
                    coverage_mode: key.coverage_mode,
                    file_view_generation: target.file_view_generation,
                    file_protection_policy: &policy,
                },
            );
            let status = match response {
                Ok(Reply::Binding(status)) => status,
                Ok(_) => return Err(mismatch()),
                Err(error) => {
                    if generation == 0 && error.code == "AGENTSIGHT_TARGET_STALE" {
                        self.release(target.registration_id)?;
                    }
                    return Err(error);
                }
            };
            ready(&key, &status, &target, next)?;
            next
        };
        // Keep the old installation until the new generation is confirmed.
        // Independent cleanup failures must not erase other receipts.
        let replacement = Replacement {
            id: requested,
            target: &target,
            generation: current_generation,
            records: &records,
        };
        *report = self.withdraw_all(previous, &old, Some(&replacement));
        if self.fence(&key.instance)? != registration {
            return Err(reject("AGENTSIGHT_CGROUP_IDENTITY_CHANGED"));
        }
        Ok(())
    }

    fn keys(&self, targets: &[TargetRef]) -> Result<Vec<Cleanup>, Failure> {
        let mut seen = std::collections::BTreeSet::new();
        targets
            .iter()
            .map(|target| {
                if !seen.insert(&target.id) {
                    return Err(reject("AGENTSIGHT_DUPLICATE_TARGET_REFERENCE"));
                }
                self.key(target)
            })
            .collect()
    }

    fn withdraw(
        &self,
        key: &Cleanup,
        replacement: Option<&Replacement<'_>>,
    ) -> Result<Option<Uuid>, Failure> {
        // v5 correlates the lookup by request ID and the immutable Binding UUID.
        // A missing record says nothing about a future, delayed Apply.
        let status = match self.get(key) {
            Ok(status) => status,
            Err(error) if error.code == "AGENTSIGHT_NOT_FOUND" => return Ok(None),
            Err(error) => return Err(error),
        };
        if let Some(current) = replacement {
            current.validate_prior(&status)?;
        }
        let registration_id = status.target.registration_id;
        let done = match wire::call(
            &self.socket,
            &Operation::DetachCgroupFilePolicy {
                registration_id,
                binding_id: status.binding_id,
                expected_generation: status.generation,
            },
        ) {
            Ok(Reply::Detached(done)) => done,
            Ok(_) => return Err(mismatch()),
            Err(error) if error.code == "AGENTSIGHT_NOT_FOUND" => return Ok(Some(registration_id)),
            Err(error) => return Err(error),
        };
        key.validate_status(&done)?;
        if done.target != status.target
            || done.generation != status.generation
            || done.state != State::Detached
            || done.policy_committed
            || done.coverage_ready
        {
            return Err(mismatch());
        }
        Ok(Some(registration_id))
    }

    fn withdraw_all(
        &self,
        targets: &[TargetRef],
        keys: &[Cleanup],
        replacement: Option<&Replacement<'_>>,
    ) -> DeploymentReport {
        let mut report = DeploymentReport {
            observations: Vec::with_capacity(targets.len()),
            error: None,
        };
        let mut registrations = std::collections::BTreeMap::new();
        for (key, target) in keys.iter().zip(targets) {
            let presence = match self.withdraw(key, replacement) {
                Ok(registration) => {
                    if replacement.is_none()
                        && let Some(id) = registration
                    {
                        registrations.insert(id, &key.instance);
                    }
                    Presence::Absent
                }
                Err(error) => {
                    if report.error.is_none() || error.kind == FailureKind::Rejected {
                        report.error = Some(error);
                    }
                    Presence::Unknown
                }
            };
            report.observations.push(Observation {
                target: target.clone(),
                presence,
            });
        }
        // Registration retirement is best effort after confirmed withdrawal.
        for (id, instance) in registrations {
            if let Err(error) = self.release_if_unused(instance, id) {
                tracing::warn!(
                    code = %error.code,
                    "Could not retire cgroup registration after policy withdrawal"
                );
            }
        }
        report
    }

    fn release_if_unused(
        &self,
        old: &CgroupIdentity,
        registration_id: Uuid,
    ) -> Result<(), Failure> {
        if self.current(old)?.is_some() {
            return Ok(());
        }
        // Never detach another Binding to resolve a registration conflict.
        // Sight also checks for committed policies atomically on release.
        let Reply::Bindings(records) = wire::call(&self.socket, &Operation::ListBindings)? else {
            return Err(mismatch());
        };
        for record in records {
            if record.target.registration_id == registration_id {
                Cleanup::validate_target(old, &record.target)?;
                if record.policy_committed {
                    return Ok(());
                }
            }
        }
        self.release(registration_id)
    }

    fn release(&self, registration_id: Uuid) -> Result<(), Failure> {
        match wire::call(
            &self.socket,
            &Operation::ReleaseCgroupTarget { registration_id },
        ) {
            Ok(Reply::Released {
                registration_id: id,
            }) if id == registration_id => Ok(()),
            Ok(_) => Err(mismatch()),
            Err(error) if error.code == "AGENTSIGHT_NOT_FOUND" => Ok(()),
            Err(error) => Err(error),
        }
    }
}

/// Generations are per registration, including detached records. Never adopt
/// another Binding's generation as permission to replace its policy.
fn history(
    records: &[Status],
    target: &Target,
    key: &Cleanup,
    old: &[Cleanup],
) -> Result<(u32, bool), Failure> {
    let mut generation = 0;
    let mut active = None;
    let mut seen = std::collections::BTreeSet::new();
    let requested = key.id();
    for status in records {
        if status.target.registration_id != target.registration_id {
            if status.binding_id == requested {
                return Err(mismatch());
            }
            continue;
        }
        if status.target != *target || status.generation == 0 || !seen.insert(status.generation) {
            return Err(mismatch());
        }
        generation = generation.max(status.generation);
        if (status.policy_committed || status.binding_id == requested)
            && active.replace(status).is_some()
        {
            return Err(mismatch());
        }
    }
    if let Some(status) = active {
        if status.binding_id == requested {
            ready(key, status, target, generation)?;
            return Ok((generation, true));
        }
        let prior = old
            .iter()
            .find(|prior| prior.id() == status.binding_id)
            .ok_or_else(|| reject("AGENTSIGHT_CGROUP_BINDING_CONFLICT"))?;
        prior.validate_status(status)?;
        if status.generation != generation
            || status.superseded_by_binding_id.is_some()
            || matches!(
                status.state,
                State::Detached | State::Superseded | State::Registered
            )
        {
            return Err(mismatch());
        }
    }
    Ok((generation, false))
}

// A replay must use exactly the coverage selected before registration.
fn policy_digest(mode: CoverageMode, content: &[u8]) -> String {
    match mode {
        CoverageMode::Full => digest(content),
        CoverageMode::FileSyscalls => digest(&[b"file_syscalls\0".as_slice(), content].concat()),
    }
}

fn ready(key: &Cleanup, status: &Status, target: &Target, generation: u32) -> Result<(), Failure> {
    key.validate_status(status)?;
    if status.target != *target
        || status.generation != generation
        || status.superseded_by_binding_id.is_some()
        || (!status.audit_ready && !status.gaps.iter().any(|gap| gap == "audit_unavailable"))
    {
        return Err(mismatch());
    }
    if status.state != State::Enforced || !status.policy_committed || !status.coverage_ready {
        return Err(retry("AGENTSIGHT_DEPLOYMENT_NOT_READY"));
    }
    Ok(())
}

impl TargetDeploymentClient for CgroupClient {
    fn prepare_apply(&self, plan: &TargetBindingPlan) -> Result<PreparedApply, Failure> {
        let plan = parse_plan(plan).map_err(|e| failure(&e))?;
        let instance = match plan.scope {
            AgentSightScopePlan::Cgroup { instance } => instance,
            AgentSightScopePlan::Session {
                instance,
                session_id,
            } => {
                if plan.schema_version != AGENTSIGHT_SESSION_BINDING_PLAN_SCHEMA_VERSION
                    || instance.validate().is_err()
                    || !valid_session_id(&session_id)
                {
                    return Err(reject("AGENTSIGHT_INVALID_SESSION_PLAN"));
                }
                return self.prepare_session(instance, session_id, &plan.policy);
            }
            AgentSightScopePlan::ProcessTree { .. } => {
                return Err(reject("AGENTSIGHT_INVALID_SCOPE"));
            }
        };
        if plan.schema_version != AGENTSIGHT_CGROUP_BINDING_PLAN_SCHEMA_VERSION
            || instance.validate().is_err()
            || !self.socket.is_absolute()
        {
            return Err(reject("AGENTSIGHT_INVALID_CGROUP_PLAN"));
        }
        if plan.policy.media_type != FILE_PROTECTION_POLICY_MEDIA_TYPE {
            return Err(reject("AGENTSIGHT_UNSUPPORTED_POLICY_ARTIFACT"));
        }
        let policy = file_policy(&plan.policy.content).map_err(|e| failure(&e))?;
        self.fence(&instance)?;
        let coverage_mode = self.coverage_mode(&instance, &policy)?;
        let content = plan.policy.content.into_bytes();
        let key = Cleanup {
            schema_version: 1,
            endpoint: self.socket.clone(),
            source: plan.source,
            instance,
            coverage_mode,
            digest: policy_digest(coverage_mode, &content),
        };
        Ok(PreparedApply {
            target: TargetRef {
                route: CGROUP_ROUTE.into(),
                id: key.id().to_string(),
                cleanup: serde_json::to_vec(&key)
                    .map_err(|_| reject("AGENTSIGHT_INVALID_CGROUP_PLAN"))?,
            },
            format: PREPARED.into(),
            content,
        })
    }

    fn create(&self, prepared: &PreparedApply) -> DeploymentReport {
        self.deploy(&[], prepared)
    }

    fn update(&self, previous: &[TargetRef], prepared: &PreparedApply) -> DeploymentReport {
        self.deploy(previous, prepared)
    }

    fn delete(&self, targets: &[TargetRef]) -> DeploymentReport {
        if targets.iter().any(session::is_session) {
            // Each Session group owns one stable authorization across all revisions.
            let result = match targets {
                [target] => self.clear_session(target),
                _ => Err(reject("AGENTSIGHT_INVALID_TARGET_REFERENCE")),
            };
            return DeploymentReport {
                observations: targets
                    .iter()
                    .map(|target| Observation {
                        target: target.clone(),
                        presence: if result.is_ok() {
                            Presence::Absent
                        } else {
                            Presence::Unknown
                        },
                    })
                    .collect(),
                error: result.err(),
            };
        }
        match self.keys(targets) {
            Ok(keys) => self.withdraw_all(targets, &keys, None),
            Err(error) => DeploymentReport {
                observations: Vec::new(),
                error: Some(error),
            },
        }
    }
}

fn mismatch() -> Failure {
    retry("AGENTSIGHT_APPLY_RESPONSE_MISMATCH")
}
fn retry(code: &str) -> Failure {
    Failure::new(FailureKind::Retryable, code)
}
fn reject(code: &str) -> Failure {
    Failure::new(FailureKind::Rejected, code)
}
