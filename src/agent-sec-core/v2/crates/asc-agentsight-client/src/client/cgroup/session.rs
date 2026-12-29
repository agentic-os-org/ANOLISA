//! A single Runtime hosts independent Session deny policies on the cgroup socket.

use std::path::PathBuf;

use asc_policy_types::binding::{CgroupAttributes, CgroupHierarchy, CgroupIdentity};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

use super::super::{AgentSightPolicyPlan, valid_file_protection};
use super::{
    CGROUP_ROUTE, CgroupClient, CgroupRegistration, CoverageMode,
    FILE_PROTECTION_POLICY_MEDIA_TYPE, Failure, FileProtectionPolicy, Operation, PreparedApply,
    Reply, TargetRef, Validate, digest, failure, file_policy, mismatch, reject, retry,
    valid_session_id, wire,
};

pub(super) const FORMAT: &str = "agentsight.session.apply.v1";
const PREFIX: &str = "session:";

pub(super) fn is_session(target: &TargetRef) -> bool {
    target.id.starts_with(PREFIX)
}

fn invalid() -> Failure {
    reject("AGENTSIGHT_INVALID_TARGET_REFERENCE")
}

// Preparation must not register a cgroup. Pin identity locally so a later cleanup
// can query the original authorization even after the container has disappeared.
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct SessionTarget {
    endpoint: PathBuf,
    instance: CgroupIdentity,
    session_key: String,
    digest: String,
}

impl SessionTarget {
    fn authorization_id(&self) -> Result<Uuid, Failure> {
        let name =
            serde_json::to_vec(&("agentseccore/session/v1", &self.instance, &self.session_key))
                .map_err(|_| invalid())?;
        Ok(Uuid::new_v5(&Uuid::NAMESPACE_URL, &name))
    }

    fn validate(&self) -> Result<(), Failure> {
        if !self.endpoint.is_absolute()
            || self.instance.validate().is_err()
            || !valid_session_id(&self.session_key)
        {
            return Err(invalid());
        }
        if self.instance.hierarchy != CgroupHierarchy::MemoryV1
            || !matches!(
                self.instance.attributes,
                CgroupAttributes::Kubernetes { .. }
            )
        {
            return Err(reject("AGENTSIGHT_SESSION_UNSUPPORTED"));
        }
        Ok(())
    }
}

// The remote version is call-local. Persisting it in the cleanup reference
// would change the reference on a replay of the same Binding revision.
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Intent {
    registration_id: Option<Uuid>,
    expected_version: u64,
    policy: FileProtectionPolicy,
}

#[derive(Serialize)]
#[serde(tag = "command", content = "params", rename_all = "snake_case")]
pub(super) enum Command<'a> {
    GetCapabilities,
    List { registration_id: Uuid },
    Get { authorization_id: Uuid },
    Apply(&'a Request),
}

#[derive(Deserialize)]
#[serde(tag = "response", content = "data", rename_all = "snake_case")]
pub(super) enum Response {
    Capabilities(SessionCapabilities),
    Policies(Vec<Status>),
    Policy(Status),
}

#[derive(Deserialize)]
pub(super) struct SessionCapabilities {
    carrier_abi: u32,
    file_syscalls: bool,
    shell_inheritance: bool,
    gaps: Vec<String>,
}

// List also returns sibling authorizations with deadlines and no file policy.
#[derive(Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Lifetime {
    #[default]
    Deadline,
    Instance,
}

#[derive(PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Request {
    registration_id: Uuid,
    session_key: String,
    authorization_id: Uuid,
    expected_version: u64,
    security_version: u64,
    #[serde(default)]
    lifetime: Lifetime,
    #[serde(skip_serializing_if = "Option::is_none")]
    valid_until_ms: Option<u64>,
    coverage_mode: CoverageMode,
    #[serde(skip_serializing_if = "Option::is_none")]
    file_protection_policy: Option<FileProtectionPolicy>,
}

#[derive(Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum State {
    Enforced,
    Blocked,
    Expired,
    Degraded,
    Revoked,
}

#[derive(Deserialize)]
pub(super) struct Status {
    request: Request,
    deadline_ns: Option<String>,
    state: State,
    policy_committed: bool,
    coverage_ready: bool,
}

impl Status {
    fn validate_identity(&self, key: &SessionTarget, id: Uuid) -> Result<(), Failure> {
        let old = &self.request;
        if old.authorization_id != id
            || old.session_key != key.session_key
            || old.registration_id.is_nil()
            || old.lifetime != Lifetime::Instance
            || old.valid_until_ms.is_some()
            || old.coverage_mode != CoverageMode::FileSyscalls
            || old.security_version <= old.expected_version
            || self.deadline_ns.is_some()
        {
            return Err(reject("AGENTSIGHT_SESSION_IDENTITY_CONFLICT"));
        }
        Ok(())
    }

    fn confirm(&self, request: &Request) -> Result<(), Failure> {
        if &self.request != request || self.deadline_ns.is_some() {
            return Err(mismatch());
        }
        match self.state {
            State::Enforced if self.policy_committed && self.coverage_ready => Ok(()),
            State::Revoked => Err(reject("AGENTSIGHT_SESSION_REVOKED")),
            State::Blocked => Err(reject("AGENTSIGHT_SESSION_BLOCKED")),
            State::Expired => Err(reject("AGENTSIGHT_SESSION_EXPIRED")),
            _ => Err(retry("AGENTSIGHT_SESSION_NOT_READY")),
        }
    }
}

impl CgroupClient {
    pub(super) fn prepare_session(
        &self,
        instance: CgroupIdentity,
        session_key: String,
        plan: &AgentSightPolicyPlan,
    ) -> Result<PreparedApply, Failure> {
        if plan.media_type != FILE_PROTECTION_POLICY_MEDIA_TYPE {
            return Err(reject("AGENTSIGHT_UNSUPPORTED_POLICY_ARTIFACT"));
        }
        let policy = file_policy(&plan.content).map_err(|e| failure(&e))?;
        let key = SessionTarget {
            endpoint: self.socket.clone(),
            instance,
            session_key,
            digest: policy_hash(&policy)?,
        };
        key.validate()?;
        self.session_registration(&key)?;
        self.check_session_capabilities()?;
        let authorization_id = key.authorization_id()?;
        let current = self.get_session(&key, authorization_id)?;
        if current.as_ref().is_some_and(|s| s.state == State::Revoked) {
            return Err(reject("AGENTSIGHT_SESSION_REVOKED"));
        }

        Ok(PreparedApply {
            target: TargetRef {
                route: CGROUP_ROUTE.into(),
                id: format!("{PREFIX}{authorization_id}"),
                cleanup: serde_json::to_vec(&key).map_err(|_| invalid())?,
            },
            format: FORMAT.into(),
            content: serde_json::to_vec(&Intent {
                registration_id: current.as_ref().map(|s| s.request.registration_id),
                expected_version: current.map_or(0, |s| s.request.security_version),
                policy,
            })
            .map_err(|_| invalid())?,
        })
    }

    fn check_session_capabilities(&self) -> Result<(), Failure> {
        let Response::Capabilities(caps) = self.session_call(Command::GetCapabilities)? else {
            return Err(mismatch());
        };
        // A disabled holder still advertises ABI v3. Other gaps can describe coverage limits.
        if caps
            .gaps
            .iter()
            .any(|gap| gap == "session_execution_disabled")
        {
            return Err(reject("AGENTSIGHT_SESSION_DISABLED"));
        }
        if caps.carrier_abi != 3 || !caps.file_syscalls || !caps.shell_inheritance {
            return Err(reject("AGENTSIGHT_SESSION_UNSUPPORTED"));
        }
        Ok(())
    }

    fn session_registration(&self, key: &SessionTarget) -> Result<CgroupRegistration, Failure> {
        match self.fence(&key.instance)? {
            CgroupRegistration::Directory => {
                Err(reject("AGENTSIGHT_SESSION_REQUIRES_OBSERVED_TARGET"))
            }
            observed @ CgroupRegistration::Observed { .. } => Ok(observed),
        }
    }

    fn session_key(&self, target: &TargetRef) -> Result<(SessionTarget, Uuid), Failure> {
        if target.route != CGROUP_ROUTE || target.cleanup.len() > 4096 {
            return Err(invalid());
        }
        let key: SessionTarget = serde_json::from_slice(&target.cleanup).map_err(|_| invalid())?;
        key.validate()?;
        let id = key.authorization_id()?;
        if target.id != format!("{PREFIX}{id}") || key.endpoint != self.socket {
            return Err(invalid());
        }
        Ok((key, id))
    }

    pub(super) fn install_session(&self, prepared: &PreparedApply) -> Result<(), Failure> {
        let (key, authorization_id) = self.session_key(&prepared.target)?;
        let invalid_plan = || reject("AGENTSIGHT_INVALID_PREPARED");
        if prepared.content.len() > super::super::MAX_PLAN_BYTES {
            return Err(invalid_plan());
        }
        let Intent {
            registration_id: prior_registration,
            expected_version,
            policy,
        } = serde_json::from_slice(&prepared.content).map_err(|_| invalid_plan())?;
        if !valid_file_protection(&policy) || policy_hash(&policy)? != key.digest {
            return Err(invalid_plan());
        }
        let registration = self.session_registration(&key)?;
        let registration_id = self.register(&key.instance, registration)?.registration_id;
        if prior_registration.is_some_and(|id| id != registration_id) {
            return Err(reject("AGENTSIGHT_SESSION_IDENTITY_CONFLICT"));
        }
        let Response::Policies(records) = self.session_call(Command::List { registration_id })?
        else {
            return Err(mismatch());
        };
        let mut current = None;
        for status in records {
            let old = &status.request;
            if old.registration_id != registration_id {
                return Err(mismatch());
            }
            if old.session_key == key.session_key || old.authorization_id == authorization_id {
                status.validate_identity(&key, authorization_id)?;
                if current.replace(status).is_some() {
                    return Err(mismatch());
                }
            }
        }
        if self.session_registration(&key)? != registration {
            return Err(reject("AGENTSIGHT_CGROUP_IDENTITY_CHANGED"));
        }
        if let Some(status) = &current {
            if status.state == State::Revoked {
                return Err(reject("AGENTSIGHT_SESSION_REVOKED"));
            }
            // A blocked installation consumes its version. A new attempt may repair it.
            let old = &status.request;
            let replay = old.expected_version == expected_version
                && expected_version.checked_add(1) == Some(old.security_version);
            if (old.security_version == expected_version || replay)
                && old.file_protection_policy.as_ref() == Some(&policy)
                && status.state != State::Blocked
            {
                return status.confirm(&status.request);
            }
        }
        if current.map_or(0, |s| s.request.security_version) != expected_version {
            return Err(retry("AGENTSIGHT_SESSION_VERSION_CONFLICT"));
        }
        self.replace_session(&key, registration_id, expected_version, Some(policy))
    }

    pub(super) fn clear_session(&self, target: &TargetRef) -> Result<(), Failure> {
        let (key, id) = self.session_key(target)?;
        let Some(status) = self.get_session(&key, id)? else {
            return Ok(());
        };
        if status.state == State::Revoked {
            return Ok(());
        }
        let old = &status.request;
        if old
            .file_protection_policy
            .as_ref()
            .is_none_or(|p| p.targets.is_empty())
            && status.state != State::Blocked
        {
            return status.confirm(old);
        }
        self.replace_session(&key, old.registration_id, old.security_version, None)
    }

    fn replace_session(
        &self,
        key: &SessionTarget,
        registration_id: Uuid,
        expected_version: u64,
        file_protection_policy: Option<FileProtectionPolicy>,
    ) -> Result<(), Failure> {
        let authorization_id = key.authorization_id()?;
        let request = Request {
            registration_id,
            session_key: key.session_key.clone(),
            authorization_id,
            expected_version,
            security_version: expected_version
                .checked_add(1)
                .ok_or_else(|| reject("AGENTSIGHT_SESSION_VERSION_EXHAUSTED"))?,
            lifetime: Lifetime::Instance,
            valid_until_ms: None,
            coverage_mode: CoverageMode::FileSyscalls,
            file_protection_policy,
        };
        match self.session_call(Command::Apply(&request)) {
            Ok(Response::Policy(status)) => status.confirm(&request),
            Ok(_) => Err(mismatch()),
            // The enforcer may have committed or recorded a blocked version.
            // Never advance the version in response to an ambiguous write.
            Err(error) => match self.get_session(key, authorization_id) {
                // Keep the original retry classification if installation failed.
                Ok(Some(status)) if status.request == request && status.state != State::Blocked => {
                    status.confirm(&request)
                }
                _ => Err(error),
            },
        }
    }

    fn get_session(
        &self,
        key: &SessionTarget,
        authorization_id: Uuid,
    ) -> Result<Option<Status>, Failure> {
        match self.session_call(Command::Get { authorization_id }) {
            Ok(Response::Policy(status)) => {
                status.validate_identity(key, authorization_id)?;
                Ok(Some(status))
            }
            Ok(_) => Err(mismatch()),
            Err(e) if e.code == "AGENTSIGHT_NOT_FOUND" => Ok(None),
            Err(e) => Err(e),
        }
    }

    fn session_call(&self, command: Command<'_>) -> Result<Response, Failure> {
        let lookup = matches!(command, Command::List { .. });
        match wire::call(&self.socket, &Operation::Session(command)) {
            Ok(Reply::Session(response)) => Ok(response),
            Ok(_) => Err(mismatch()),
            Err(e)
                if (lookup && e.code == "AGENTSIGHT_NOT_FOUND")
                    || e.code == "AGENTSIGHT_UNSUPPORTED_ENVIRONMENT" =>
            {
                Err(retry("AGENTSIGHT_SESSION_NOT_READY"))
            }
            Err(e) => Err(e),
        }
    }
}

fn policy_hash(policy: &FileProtectionPolicy) -> Result<String, Failure> {
    serde_json::to_vec(policy)
        .map(|v| digest(&v))
        .map_err(|_| invalid())
}
