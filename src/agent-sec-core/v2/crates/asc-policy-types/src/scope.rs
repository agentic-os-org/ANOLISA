//! Target-independent Policy Scope contracts.

use serde::{Deserialize, Serialize};

use crate::error::{Validate, ValidationError};
use crate::identifiers::{ResourceId, Revision};

/// Caller intent used to locate a future trusted execution-domain identity.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(
    tag = "kind",
    rename_all = "snake_case",
    rename_all_fields = "camelCase",
    deny_unknown_fields
)]
pub enum ScopeSelector {
    /// Pins the first observed instance of this PID; never follows PID reuse.
    Pid { pid: u32 },
    /// Continuously selects existing and future processes.
    Process {
        /// Exactly one name or normalized executable path.
        #[serde(rename = "match")]
        matcher: ProcessMatcher,
    },
    /// A trusted deployment's named container in exactly one Kubernetes Pod.
    KubernetesContainerCgroup {
        pod_uid: String,
        container_name: String,
    },
    /// Caller-observed cgroup id.
    CgroupId { cgroup_id: u64 },
}

impl ScopeSelector {
    /// Only cgroup workers may submit these selectors to the repository.
    pub fn is_cgroup(&self) -> bool {
        matches!(
            self,
            Self::CgroupId { .. } | Self::KubernetesContainerCgroup { .. }
        )
    }
}

impl Validate for ScopeSelector {
    fn validate(&self) -> Result<(), ValidationError> {
        match self {
            Self::Pid { pid: 0 } => Err(ValidationError::new("pid", "must be positive")),
            Self::CgroupId { cgroup_id: 0 } => {
                Err(ValidationError::new("cgroupId", "must be positive"))
            }
            Self::CgroupId { cgroup_id: 1 } => Err(ValidationError::new(
                "cgroupId",
                "must identify a non-root cgroup",
            )),
            Self::KubernetesContainerCgroup {
                pod_uid,
                container_name,
            } => {
                if !valid_uuid(pod_uid) || !valid_container_name(container_name) {
                    return Err(ValidationError::new(
                        "selector",
                        "invalid Pod UID or container name",
                    ));
                }
                Ok(())
            }
            Self::Process { matcher } => matcher.validate(),
            Self::Pid { .. } | Self::CgroupId { .. } => Ok(()),
        }
    }
}

/// Kubernetes container names are DNS labels.
pub fn valid_container_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 63
        && !name.starts_with('-')
        && !name.ends_with('-')
        && name
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
}

/// Canonical Linux boot and Kubernetes Pod UUID text used in kernel directory names.
pub fn valid_uuid(id: &str) -> bool {
    id.len() == 36
        && id != "00000000-0000-0000-0000-000000000000"
        && id.bytes().enumerate().all(|(i, b)| {
            if matches!(i, 8 | 13 | 18 | 23) {
                b == b'-'
            } else {
                b.is_ascii_digit() || (b'a'..=b'f').contains(&b)
            }
        })
}

/// Exactly one process selection criterion; combinations and unknown fields reject.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(untagged, deny_unknown_fields)]
pub enum ProcessMatcher {
    /// Exact kernel process name (`/proc/PID/comm`).
    Name {
        #[serde(rename = "processName")]
        process_name: String,
    },
    /// Exact normalized absolute executable path; no prefix or glob matching.
    Executable { executable: String },
    /// Exact normalized absolute path equal to one whole `/proc/PID/cmdline` argument.
    ///
    /// Identifies script Agents whose executable is a shared interpreter. Arguments are
    /// caller-controlled, so this identifies processes within the owner UID; it does not
    /// authenticate them.
    CmdlineArg {
        #[serde(rename = "cmdlineArg")]
        cmdline_arg: String,
    },
}

fn is_normalized_absolute_path(path: &str) -> bool {
    path.starts_with('/')
        && path != "/"
        && !path.contains("//")
        && !path.ends_with('/')
        && !path.chars().any(char::is_control)
        && !path.split('/').any(|part| matches!(part, "." | ".."))
}

impl Validate for ProcessMatcher {
    fn validate(&self) -> Result<(), ValidationError> {
        match self {
            Self::Name { process_name }
                if process_name.is_empty()
                    || process_name.len() > 15
                    || process_name.chars().any(char::is_control)
                    || process_name.contains('/') =>
            {
                Err(ValidationError::new(
                    "processName",
                    "must be a kernel process name of 1..15 bytes",
                ))
            }
            Self::Executable { executable } if !is_normalized_absolute_path(executable) => {
                Err(ValidationError::new(
                    "executable",
                    "must be a normalized absolute executable path",
                ))
            }
            Self::CmdlineArg { cmdline_arg } if !is_normalized_absolute_path(cmdline_arg) => Err(
                ValidationError::new("cmdlineArg", "must be a normalized absolute path"),
            ),
            _ => Ok(()),
        }
    }
}

/// An exact Policy revision assigned to the selected subjects.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct PolicyReference {
    pub policy_id: ResourceId,
    pub policy_revision: Revision,
}

/// Assignment lifecycle; configuration remains immutable.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum ScopeStatus {
    /// Discovery may admit new instances.
    #[default]
    Active,
    /// Admission is closed while owned deployments are cleaned up.
    Deleting,
}

/// Receipt for an idempotent Scope deletion request.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ScopeDeletion {
    /// Assignment whose admission is closed.
    pub scope_id: ResourceId,
    /// True only after discovery has stopped and all child responsibilities are gone.
    pub completed: bool,
}

/// Immutable assignment with complete policy snapshots.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct PreparedScope {
    /// Stable assignment identity, never reused.
    pub scope_id: ResourceId,
    /// Authored selection criteria.
    pub selector: ScopeSelector,
    /// Server-resolved authored Policy revisions.
    pub policy_snapshots: Vec<crate::policy::PreparedPolicy>,
    /// Kernel UID required for credential-bearing process assignments.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub owner_uid: Option<u32>,
    /// Mutable lifecycle, independent of policy revisions.
    pub status: ScopeStatus,
}

impl PreparedScope {
    /// Backend for a derived assignment; legacy and manual assignments have no selection.
    pub fn automatic_backend(&self) -> Option<crate::policy::DeploymentBackend> {
        self.policy_snapshots
            .first()?
            .deployment
            .as_ref()
            .map(|selection| selection.backend)
    }

    /// Whether any pinned Policy has been deleted or replaced in the current source set.
    #[must_use]
    pub fn has_superseded_policy(&self, sources: &[(ResourceId, Revision)]) -> bool {
        self.policy_snapshots.iter().any(|policy| {
            !sources
                .iter()
                .any(|(id, revision)| id == &policy.policy_id && *revision == policy.revision)
        })
    }

    /// Whether pinned policies require credential execution and durable release.
    pub fn uses_credentials(&self) -> bool {
        self.policy_snapshots
            .iter()
            .any(crate::policy::PreparedPolicy::uses_credentials)
    }
}

impl Validate for PreparedScope {
    fn validate(&self) -> Result<(), ValidationError> {
        if self.policy_snapshots.is_empty() || self.policy_snapshots.len() > 32 {
            return Err(ValidationError::new(
                "policyTemplates",
                "requires 1..32 policies",
            ));
        }
        let backend = self.automatic_backend();
        if self.selector.is_cgroup()
            && (self.owner_uid.is_some()
                || self.uses_credentials()
                || backend == Some(crate::policy::DeploymentBackend::Gateway))
        {
            return Err(ValidationError::new(
                "selector",
                "cgroup targets accept file policies only",
            ));
        }
        for (index, policy) in self.policy_snapshots.iter().enumerate() {
            if !self.selector.is_cgroup()
                && policy
                    .deployment
                    .as_ref()
                    .is_some_and(crate::policy::DeploymentSelection::has_sessions)
            {
                return Err(ValidationError::new(
                    "policyTemplates",
                    "session statements require a cgroup scope",
                ));
            }
            if policy
                .deployment
                .as_ref()
                .map(|selection| selection.backend)
                != backend
                || policy
                    .deployment
                    .as_ref()
                    .is_some_and(|selection| selection.statement_ids.is_empty())
            {
                return Err(ValidationError::new(
                    "policyTemplates",
                    "requires consistent deployment selections",
                ));
            }
            policy.validate()?;
            if self.policy_snapshots[..index]
                .iter()
                .any(|p| p.policy_id == policy.policy_id)
            {
                return Err(ValidationError::new("policyTemplates", "duplicate policy"));
            }
        }
        if self.uses_credentials()
            && (self.owner_uid.is_none_or(|uid| uid == 0)
                || !matches!(self.selector, ScopeSelector::Process { .. }))
        {
            return Err(ValidationError::new(
                "ownerUid",
                "credential scopes require a non-root UID and continuous process selector",
            ));
        }
        self.selector.validate()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn process_name_selectors_keep_one_exact_kernel_name_of_at_most_15_bytes() {
        for (name, valid) in [
            ("cosh", true),
            ("cosh-shell", true),
            ("abcdefghijklmno", true),
            ("abcdefghijklmnö", false),
        ] {
            let wire = serde_json::json!({"kind":"process", "match":{"processName":name}});
            let selector: ScopeSelector = serde_json::from_value(wire.clone()).unwrap();
            assert_eq!(selector.validate().is_ok(), valid);
            assert_eq!(serde_json::to_value(selector).unwrap(), wire);
        }
    }

    #[test]
    fn process_matchers_reject_combinations_and_noncanonical_paths() {
        for input in [
            "{}",
            r#"{"processName":"agent","executable":"/bin/agent"}"#,
            r#"{"processName":"agent","extra":true}"#,
            r#"{"executable":"/bin/node","cmdlineArg":"/usr/local/bin/agent"}"#,
        ] {
            assert!(serde_json::from_str::<ProcessMatcher>(input).is_err());
        }
        assert_eq!(
            serde_json::from_str::<ProcessMatcher>(r#"{"cmdlineArg":"/usr/local/bin/agent"}"#)
                .unwrap(),
            ProcessMatcher::CmdlineArg {
                cmdline_arg: "/usr/local/bin/agent".to_owned()
            }
        );
        for path in ["relative", "/a/../b", "/a/./b", "/a//b", "/a/", "/"] {
            assert!(
                ProcessMatcher::Executable {
                    executable: path.to_owned()
                }
                .validate()
                .is_err()
            );
            assert_eq!(
                ProcessMatcher::CmdlineArg {
                    cmdline_arg: path.to_owned()
                }
                .validate()
                .unwrap_err()
                .path,
                "cmdlineArg"
            );
        }
        assert!(
            ProcessMatcher::Executable {
                executable: "/opt/agent".to_owned()
            }
            .validate()
            .is_ok()
        );
        assert!(
            ProcessMatcher::Name {
                process_name: String::new()
            }
            .validate()
            .is_err()
        );
    }

    #[test]
    fn scope_validation_rejects_unusable_selectors() {
        assert_eq!(
            ScopeSelector::Pid { pid: 0 }.validate().unwrap_err().path,
            "pid"
        );

        assert_eq!(
            ScopeSelector::CgroupId { cgroup_id: 0 }
                .validate()
                .unwrap_err()
                .path,
            "cgroupId"
        );
    }
}
