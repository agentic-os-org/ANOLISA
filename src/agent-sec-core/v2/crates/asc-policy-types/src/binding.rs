//! Complete target-independent immutable Policy Binding specifications.

use serde::{Deserialize, Serialize};

use crate::error::{Validate, ValidationError};
use crate::identifiers::{ResourceId, Revision};
use crate::policy::PreparedPolicy;
use crate::process_discovery::ProcessIdentity;
use crate::scope::ScopeSelector;

/// A cgroup number has meaning only within its kernel boot and hierarchy.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CgroupHierarchy {
    UnifiedV2,
    MemoryV1,
}

/// Extra identity evidence for the source that resolved a cgroup.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(untagged, deny_unknown_fields)]
pub enum CgroupAttributes {
    Kubernetes {
        #[serde(rename = "podUid")]
        pod_uid: String,
        #[serde(rename = "containerName")]
        container_name: String,
        #[serde(rename = "containerId")]
        container_id: String,
    },
    Host {},
}

/// A single kernel object. Retain the flat Kubernetes fields in persisted receipts.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CgroupIdentity {
    /// Source-specific evidence identifying the workload instance.
    #[serde(flatten)]
    pub attributes: CgroupAttributes,
    /// Boot ID of the kernel where the cgroup was observed.
    pub boot_id: String,
    /// Hierarchy used to resolve and enforce this identity.
    pub hierarchy: CgroupHierarchy,
    /// Kernel ID of the selected non-root cgroup, including all 64 bits.
    pub cgroup_id: u64,
}

impl Validate for CgroupIdentity {
    fn validate(&self) -> Result<(), ValidationError> {
        use crate::scope::{valid_container_name, valid_uuid};
        if !valid_uuid(&self.boot_id) || self.cgroup_id <= 1 {
            return Err(ValidationError::new(
                "cgroup",
                "requires a verified boot and non-root cgroup",
            ));
        }
        if let CgroupAttributes::Kubernetes {
            pod_uid,
            container_name,
            container_id,
        } = &self.attributes
        {
            let valid_id = container_id
                .strip_prefix("containerd://")
                .is_some_and(|id| {
                    id.len() == 64
                        && id
                            .bytes()
                            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
                });
            if !valid_uuid(pod_uid) || !valid_container_name(container_name) || !valid_id {
                return Err(ValidationError::new(
                    "container",
                    "requires a verified Kubernetes instance",
                ));
            }
        }
        Ok(())
    }
}

/// Exactly one discovered subject. The process variant retains the original wire field.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub enum BindingInstance {
    Process(ProcessIdentity),
    #[serde(alias = "kubernetesContainerCgroup")]
    Cgroup(CgroupIdentity),
}

impl BindingInstance {
    /// Mutable access to a process subject, when present.
    pub fn process_mut(&mut self) -> Option<&mut ProcessIdentity> {
        match self {
            Self::Process(p) => Some(p),
            Self::Cgroup(_) => None,
        }
    }
    /// Returns the PID identity for process-specific backends.
    pub fn process(&self) -> Option<&ProcessIdentity> {
        if let Self::Process(p) = self {
            Some(p)
        } else {
            None
        }
    }
}

/// Assignment provenance and the concrete instance selected for this Binding.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct BindingScope {
    /// Owning assignment identity.
    pub scope_id: ResourceId,
    /// Original selection criteria, retained for diagnostics.
    pub selector: ScopeSelector,
    /// Concrete subject pinned at discovery.
    #[serde(flatten)]
    pub instance: BindingInstance,
    /// Further restrict a cgroup Binding without changing the shared discovery target.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub session_id: Option<String>,
}

/// Session IDs are opaque. Never normalize distinct runtime identities together.
#[must_use]
pub fn valid_session_id(id: &str) -> bool {
    id.len() <= 256 && !id.trim().is_empty() && !id.chars().any(char::is_control)
}

impl Validate for BindingScope {
    fn validate(&self) -> Result<(), ValidationError> {
        self.selector.validate().map_err(|error| {
            ValidationError::new(format!("selector.{}", error.path), error.message)
        })?;
        let mismatch = || ValidationError::new("instance", "selector and instance disagree");
        if let Some(id) = &self.session_id
            && (!self.selector.is_cgroup() || !valid_session_id(id))
        {
            return Err(ValidationError::new(
                "sessionId",
                "requires a cgroup and a visible, control-free session ID of at most 256 bytes",
            ));
        }
        let process = match (&self.selector, &self.instance) {
            (selector, BindingInstance::Cgroup(instance)) => {
                let matched = match (selector, &instance.attributes) {
                    (
                        ScopeSelector::KubernetesContainerCgroup {
                            pod_uid,
                            container_name,
                        },
                        CgroupAttributes::Kubernetes {
                            pod_uid: uid,
                            container_name: name,
                            ..
                        },
                    ) => pod_uid == uid && container_name == name,
                    (ScopeSelector::CgroupId { cgroup_id }, CgroupAttributes::Host {}) => {
                        *cgroup_id == instance.cgroup_id
                    }
                    _ => false,
                };
                if !matched {
                    return Err(mismatch());
                }
                return instance.validate();
            }
            (selector, BindingInstance::Process(_)) if selector.is_cgroup() => {
                return Err(mismatch());
            }
            (_, BindingInstance::Process(process)) => process,
        };
        if process.pid == 0
            || process.start_time == 0
            || process.boot_id.is_empty()
            || process.pid_namespace.is_empty()
        {
            return Err(ValidationError::new(
                "process",
                "requires a complete process identity",
            ));
        }
        if let ScopeSelector::Pid { pid } = self.selector
            && pid != process.pid
        {
            return Err(ValidationError::new(
                "process.pid",
                "must match the selected PID",
            ));
        }
        Ok(())
    }
}

/// Complete Adapter-independent immutable Binding specification.
///
/// Lifecycle and reconciliation state do not belong to this value. The pair
/// `(binding_id, binding_revision)` identifies exactly one immutable snapshot.
/// Repositories retain only the current snapshot; a higher revision replaces
/// the previous current record without reusing its number.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct PreparedBinding {
    /// Stable Binding identity.
    pub binding_id: ResourceId,
    /// Immutable spec revision.
    pub binding_revision: Revision,
    /// Exactly one authored Policy revision, compiled by the target Adapter.
    pub policy: PreparedPolicy,
    /// Scope provenance and the selected execution instance.
    pub scope: BindingScope,
}

impl Validate for PreparedBinding {
    fn validate(&self) -> Result<(), ValidationError> {
        self.policy.validate().map_err(|error| {
            ValidationError::new(format!("policy.{}", error.path), error.message)
        })?;
        self.scope.validate().map_err(|error| {
            ValidationError::new(format!("scope.{}", error.path), error.message)
        })?;
        let session = match &self.policy.deployment {
            Some(selection) => selection.single_session_id()?,
            None => None,
        };
        if session != self.scope.session_id.as_deref() {
            return Err(ValidationError::new(
                "scope.sessionId",
                "binding and selected statements disagree",
            ));
        }
        Ok(())
    }
}

/// Complete lifecycle state of one Binding.
///
/// Successful paths:
///
/// ```text
/// CREATE/UPDATE: PendingApply -> Applying -> Ready
/// DELETE: `PendingDelete` -> `Deleting` -> Deleted
/// ```
///
/// Only spec changes increment Binding revision. Same-spec Apply retry and all
/// Delete requests keep the revision. Pending/running Apply and Ready accept an
/// identical UPDATE as a no-op. `ApplyFailed` allows a same-spec retry.
/// During recovery PAP may move a cgroup Binding from `Ready` to
/// `PendingApply` without changing its revision. The last deployment results
/// remain visible until a worker claims the next Apply.
/// Delete intent is irreversible: `PendingDelete`, `Deleting` and `DeleteFailed` reject
/// every UPDATE. DELETE may supersede Applying; previously registered targets
/// remain responsible for cleanup, and stale results are discarded atomically.
/// Repeated pending/running DELETE is a no-op, while
/// `DeleteFailed` can retry with a fresh retry budget.
///
/// Workers claim pending work, complete Apply as Ready, or return failures to
/// pending/failed status. `Deleted` is an internal completion marker: successful
/// cleanup removes the aggregate atomically; it is not a persisted current record.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum BindingStatus {
    /// PAP accepted an Apply request; no worker has claimed it yet.
    PendingApply,
    /// A reconciler is applying the referenced immutable spec.
    Applying,
    /// Apply completed successfully.
    Ready,
    /// Apply exhausted retries or failed permanently.
    ApplyFailed,
    /// PAP accepted a Delete request; no worker has claimed it yet.
    PendingDelete,
    /// A reconciler is detaching the referenced immutable spec.
    Deleting,
    /// Internal successful detach outcome; the reconciler removes the record.
    Deleted,
    /// Detach exhausted retries or failed permanently.
    DeleteFailed,
}

impl BindingStatus {
    /// Reports whether target-side reconciliation may currently be running.
    #[must_use]
    pub const fn is_reconciling(self) -> bool {
        matches!(self, Self::Applying | Self::Deleting)
    }

    /// Returns the status produced by an identical-spec UPDATE, without changing
    /// revision. `ApplyFailed` retries; pending/running/successful Apply is a no-op.
    /// # Errors
    /// Rejects every request after Delete intent has been accepted.
    pub fn request_apply(self) -> Result<Self, ValidationError> {
        match self {
            Self::PendingApply | Self::Applying | Self::Ready => Ok(self),
            Self::ApplyFailed => Ok(Self::PendingApply),
            _ => Err(illegal_status("request Apply", self)),
        }
    }

    /// Returns the status produced by DELETE, without changing spec or revision.
    /// Supersedes a running Apply while retaining its registered cleanup targets.
    #[must_use]
    pub const fn request_delete(self) -> Self {
        match self {
            Self::PendingDelete | Self::Deleting | Self::Deleted => self,
            _ => Self::PendingDelete,
        }
    }

    /// Claims pending Apply or Delete work.
    ///
    /// # Errors
    /// Rejects non-pending source states.
    pub fn start_reconcile(self) -> Result<Self, ValidationError> {
        match self {
            Self::PendingApply => Ok(Self::Applying),
            Self::PendingDelete => Ok(Self::Deleting),
            _ => Err(illegal_status("start reconcile", self)),
        }
    }

    /// Records successful reconciliation.
    ///
    /// # Errors
    /// Rejects non-running source states.
    pub fn complete_reconcile(self) -> Result<Self, ValidationError> {
        match self {
            Self::Applying => Ok(Self::Ready),
            Self::Deleting => Ok(Self::Deleted),
            _ => Err(illegal_status("complete reconcile", self)),
        }
    }

    /// Returns failed running work to its pending state for retry.
    ///
    /// # Errors
    /// Rejects non-running source states.
    pub fn retry_reconcile(self) -> Result<Self, ValidationError> {
        match self {
            Self::Applying => Ok(Self::PendingApply),
            Self::Deleting => Ok(Self::PendingDelete),
            _ => Err(illegal_status("retry reconcile", self)),
        }
    }

    /// Records terminal reconciliation failure.
    ///
    /// # Errors
    /// Rejects non-running source states.
    pub fn fail_reconcile(self) -> Result<Self, ValidationError> {
        match self {
            Self::Applying => Ok(Self::ApplyFailed),
            Self::Deleting => Ok(Self::DeleteFailed),
            _ => Err(illegal_status("fail reconcile", self)),
        }
    }

    /// Validates a Repository compare-and-swap successor.
    ///
    /// Identical values are accepted for idempotency. Other successors must be
    /// one of the worker transitions within the same Binding revision. User
    /// requests use a separate conditional write; only spec changes bump revision.
    ///
    /// # Errors
    /// Rejects an illegal status transition.
    pub fn validate_successor(self, next: Self) -> Result<(), ValidationError> {
        if self == next {
            return Ok(());
        }
        let valid = matches!(
            (self, next),
            (Self::PendingApply, Self::Applying | Self::ApplyFailed)
                | (
                    Self::Applying,
                    Self::Ready | Self::PendingApply | Self::ApplyFailed,
                )
                | (Self::PendingDelete, Self::Deleting | Self::DeleteFailed)
                | (
                    Self::Deleting,
                    Self::Deleted | Self::PendingDelete | Self::DeleteFailed,
                )
        );
        if valid {
            Ok(())
        } else {
            Err(illegal_status("persist status", self))
        }
    }
}

fn illegal_status(operation: &str, status: BindingStatus) -> ValidationError {
    ValidationError::new("status", format!("cannot {operation} from {status:?}"))
}

/// Source statement omitted from a deployable target plan.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct SkippedStatement {
    pub statement_id: String,
    pub code: String,
    /// Keep omissions on the affected Binding when a single source spans sessions.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub session_id: Option<String>,
}

/// Observed translation result for a single PEP route.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(
    tag = "state",
    rename_all = "SCREAMING_SNAKE_CASE",
    deny_unknown_fields
)]
pub enum TranslateStatus {
    Succeeded,
    Partial { skipped: Vec<SkippedStatement> },
    Failed { error: crate::target::Failure },
}

/// Unknown means a dispatched operation has no confirmed result.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(
    tag = "state",
    rename_all = "SCREAMING_SNAKE_CASE",
    deny_unknown_fields
)]
pub enum DeployStatus {
    Succeeded,
    Failed {
        error: crate::target::Failure,
    },
    Unknown {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        error: Option<crate::target::Failure>,
    },
}

/// Latest Apply attempt on this route for the current Binding revision.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct DeploymentStatus {
    pub route: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub translate: Option<TranslateStatus>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub deploy: Option<DeployStatus>,
}

/// Lifecycle and its current explanation are one repository value.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct BindingLifecycle {
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub deployments: Vec<DeploymentStatus>,
    pub phase: BindingStatus,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<crate::target::Failure>,
}
impl From<BindingStatus> for BindingLifecycle {
    fn from(phase: BindingStatus) -> Self {
        Self {
            phase,
            error: None,
            deployments: Vec::new(),
        }
    }
}
impl std::ops::Deref for BindingLifecycle {
    type Target = BindingStatus;
    fn deref(&self) -> &BindingStatus {
        &self.phase
    }
}
impl PartialEq<BindingStatus> for BindingLifecycle {
    fn eq(&self, other: &BindingStatus) -> bool {
        self.phase == *other
    }
}
impl PartialEq<BindingLifecycle> for BindingStatus {
    fn eq(&self, other: &BindingLifecycle) -> bool {
        *self == other.phase
    }
}

/// Current Binding snapshot and its lifecycle status.
///
/// Repositories construct this value for GET/LIST and atomically replace the
/// complete value for a new desired-state revision. Reconciler status-only
/// transitions do not rewrite `spec`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct BindingView {
    /// Immutable Binding spec.
    pub spec: PreparedBinding,
    /// Mutable lifecycle status for `spec`.
    pub status: BindingLifecycle,
}

impl Validate for BindingView {
    fn validate(&self) -> Result<(), ValidationError> {
        self.spec
            .validate()
            .map_err(|error| ValidationError::new(format!("spec.{}", error.path), error.message))
    }
}
