//! Private enforcer v5 cgroup commands. The standalone `SecCore`
//! source package is built independently of the Sight workspace.

use std::io::{self, Read, Write};
use std::os::fd::OwnedFd;
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::time::{Duration, Instant};

use asc_agentsight_protocol::FileProtectionPolicy;
use asc_policy_types::binding::CgroupHierarchy;
use asc_policy_types::target::Failure;
use serde::{Deserialize, Serialize};
use socket2::{Domain, SockAddr, Socket, Type};
use uuid::Uuid;

use super::{reject, retry};

const PROTOCOL: u16 = 5;
const MAX_FRAME: usize = 1024 * 1024;
const TIMEOUT: Duration = Duration::from_secs(5);

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Hierarchy {
    V1Memory,
    V2Unified,
}

impl From<CgroupHierarchy> for Hierarchy {
    fn from(value: CgroupHierarchy) -> Self {
        match value {
            CgroupHierarchy::MemoryV1 => Self::V1Memory,
            CgroupHierarchy::UnifiedV2 => Self::V2Unified,
        }
    }
}

/// The enforcer omits the default mode on delete-only receipts.
#[derive(Clone, Copy, Default, Deserialize, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum CoverageMode {
    #[default]
    Full,
    FileSyscalls,
}

impl CoverageMode {
    #[expect(
        clippy::trivially_copy_pass_by_ref,
        reason = "serde passes a reference to skip_serializing_if"
    )]
    pub(super) fn is_full(&self) -> bool {
        *self == Self::Full
    }
}

#[derive(Serialize)]
#[serde(tag = "command", content = "params", rename_all = "snake_case")]
pub(super) enum Operation<'a> {
    GetCapabilities,
    RegisterCgroupTarget {
        kernel_boot_id: &'a str,
        hierarchy: Hierarchy,
        cgroup_id: String,
    },
    RegisterObservedCgroupTarget {
        kernel_boot_id: &'a str,
        hierarchy: Hierarchy,
        cgroup_id: String,
        root_level: u32,
        #[serde(skip_serializing_if = "Option::is_none")]
        additional_attributes: Option<AdditionalAttributes>,
    },
    ApplyCgroupFilePolicy {
        registration_id: Uuid,
        binding_id: Uuid,
        policy_id: &'a str,
        policy_revision: String,
        expected_generation: u32,
        policy_mode: &'static str,
        #[serde(skip_serializing_if = "CoverageMode::is_full")]
        coverage_mode: CoverageMode,
        file_view_generation: u64,
        file_protection_policy: &'a FileProtectionPolicy,
    },
    GetBinding {
        binding_id: Uuid,
    },
    ListBindings,
    DetachCgroupFilePolicy {
        registration_id: Uuid,
        binding_id: Uuid,
        expected_generation: u32,
    },
    ReleaseCgroupTarget {
        registration_id: Uuid,
    },
}

#[derive(Deserialize)]
struct Response {
    protocol_version: u16,
    request_id: Uuid,
    result: Result<Body, RemoteError>,
}

#[derive(Deserialize)]
struct RemoteError {
    code: String,
    #[serde(rename = "message")]
    _message: String,
}

#[derive(Deserialize)]
#[serde(tag = "response", content = "data", rename_all = "snake_case")]
enum Body {
    Cgroup(Reply),
}

#[derive(Deserialize)]
#[serde(tag = "response", content = "data", rename_all = "snake_case")]
pub(super) enum Reply {
    Capabilities(Capabilities),
    Registered(Target),
    Binding(Status),
    Bindings(Vec<Status>),
    Detached(Status),
    Released { registration_id: Uuid },
}

// Independent flags in the advertised capabilities. Missing flags grant nothing.
#[allow(clippy::struct_excessive_bools)]
#[derive(Default, Deserialize)]
#[serde(default)]
pub(super) struct Capabilities {
    pub cgroup: FileCapabilities,
    pub hierarchies: Vec<Hierarchy>,
    pub target_registration: bool,
    pub file_resolution: bool,
    pub kernel_enforcement: bool,
    pub enforcer_restart_recovery: bool,
    pub include_descendants: bool,
    pub exact_file_delete_protection: bool,
    pub directory_tree_delete_protection: bool,
}

#[derive(Default, Deserialize)]
#[serde(default)]
pub(super) struct FileCapabilities {
    pub read: bool,
    pub write: bool,
    pub delete: bool,
    pub coverage_modes: Vec<CoverageMode>,
}

#[derive(Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(super) struct KubernetesIdentity {
    pub pod_uid: String,
    pub container_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub container_name: Option<String>,
}

#[derive(Deserialize, Serialize, PartialEq, Eq)]
pub(super) struct AdditionalAttributes {
    pub kubernetes: KubernetesIdentity,
}

// Directory registrations keep their original flat fields. An observed
// target carries either the Kubernetes extension or no deployment attributes.
#[derive(Deserialize, PartialEq, Eq)]
#[serde(untagged, deny_unknown_fields)]
pub(super) enum TargetIdentity {
    Observed {
        additional_attributes: AdditionalAttributes,
    },
    Directory(KubernetesIdentity),
    Host {},
}

#[derive(Deserialize, PartialEq, Eq)]
pub(super) struct Target {
    pub registration_id: Uuid,
    pub kernel_boot_id: Uuid,
    #[serde(flatten)]
    pub identity: TargetIdentity,
    pub hierarchy: Hierarchy,
    pub cgroup_id: String,
    pub root_level: u32,
    pub include_descendants: bool,
    pub file_view_generation: u64,
}

#[derive(Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(super) enum State {
    Registered,
    CommittedPartial,
    Enforced,
    Degraded,
    Superseded,
    Detached,
}

#[derive(Deserialize)]
pub(super) struct Status {
    pub target: Target,
    pub binding_id: Uuid,
    pub policy_id: String,
    pub policy_revision: String,
    #[serde(default)]
    pub coverage_mode: CoverageMode,
    pub generation: u32,
    pub state: State,
    pub policy_committed: bool,
    pub coverage_ready: bool,
    pub audit_ready: bool,
    pub gaps: Vec<String>,
    pub superseded_by_binding_id: Option<Uuid>,
}

pub(super) fn call(path: &Path, operation: &Operation<'_>) -> Result<Reply, Failure> {
    let id = Uuid::new_v4();
    let mut frame = serde_json::to_vec(&serde_json::json!({
        "protocol_version": PROTOCOL, "request_id": id,
        "command": {"command":"cgroup", "params":{"operation":operation}}
    }))
    .map_err(|_| reject("AGENTSIGHT_REQUEST_SERIALIZATION_FAILED"))?;
    if frame.len() > MAX_FRAME {
        return Err(reject("AGENTSIGHT_REQUEST_TOO_LARGE"));
    }
    frame.push(b'\n');
    let bytes = exchange(path, &frame).map_err(|error| match error.kind() {
        io::ErrorKind::PermissionDenied => reject("AGENTSIGHT_CGROUP_UNAUTHORIZED"),
        io::ErrorKind::InvalidData => retry("AGENTSIGHT_INVALID_CGROUP_RESPONSE"),
        _ => retry("AGENTSIGHT_CGROUP_TRANSPORT_UNAVAILABLE"),
    })?;
    let reply: Response =
        serde_json::from_slice(&bytes).map_err(|_| retry("AGENTSIGHT_INVALID_CGROUP_RESPONSE"))?;
    if reply.protocol_version != PROTOCOL {
        return Err(reject("AGENTSIGHT_UNSUPPORTED_PROTOCOL"));
    }
    // The enforcer may reject a peer before it has read a request ID.
    if reply.request_id != id
        && !(reply.request_id.is_nil()
            && matches!(&reply.result, Err(error) if matches!(error.code.as_str(), "unauthorized" | "invalid_frame" | "busy")))
    {
        return Err(retry("AGENTSIGHT_CGROUP_REQUEST_MISMATCH"));
    }
    match reply.result {
        Ok(Body::Cgroup(response)) => Ok(response),
        Err(error) => Err(remote_error(operation, &error.code)),
    }
}

fn remote_error(operation: &Operation<'_>, code: &str) -> Failure {
    let failure = match code {
        // A failed identity observation cannot establish absence during retirement.
        "target_identity_unavailable" => {
            let classify = if matches!(
                operation,
                Operation::RegisterCgroupTarget { .. }
                    | Operation::RegisterObservedCgroupTarget { .. }
                    | Operation::ApplyCgroupFilePolicy { .. }
                    | Operation::GetBinding { .. }
                    | Operation::DetachCgroupFilePolicy { .. }
            ) {
                retry
            } else {
                reject
            };
            return classify(Failure::AGENTSIGHT_TARGET_IDENTITY_UNAVAILABLE);
        }
        "container_name_required"
            if matches!(operation, Operation::RegisterObservedCgroupTarget { .. }) =>
        {
            return reject("AGENTSIGHT_CONTAINER_NAME_REQUIRED");
        }
        // Older enforcers may advertise target_registration but only accept
        // directory-backed targets. Never switch identity sources on rejection.
        "unknown_command" | "unsupported_command" | "invalid_request" | "invalid_frame"
            if matches!(operation, Operation::RegisterObservedCgroupTarget { .. }) =>
        {
            return reject("AGENTSIGHT_OBSERVED_REGISTRATION_REJECTED");
        }
        // The PID route's binding conflict is retried on each discovery
        // tick. A foreign container registration needs an ownership change.
        "binding_conflict" => return reject("AGENTSIGHT_CGROUP_BINDING_CONFLICT"),
        "commit_indeterminate" | "internal_error" | "busy" | "generation_conflict" => retry,
        "unsupported_protocol"
        | "invalid_frame"
        | "invalid_request"
        | "unauthorized"
        | "unsupported_environment"
        | "unsupported_policy"
        | "target_stale"
        | "registration_conflict"
        | "scope_overlap"
        | "file_view_unavailable"
        | "invalid_file_object"
        | "preexisting_mapping_unsafe"
        | "coverage_unverified"
        | "capacity_exceeded"
        | "not_found" => reject,
        _ => return reject("AGENTSIGHT_UNKNOWN_CGROUP_ERROR"),
    };
    failure(&format!("AGENTSIGHT_{}", code.to_ascii_uppercase()))
}

#[cfg(target_os = "linux")]
fn peer_uid(stream: &UnixStream) -> io::Result<u32> {
    use nix::sys::socket::{getsockopt, sockopt::PeerCredentials};
    Ok(getsockopt(stream, PeerCredentials)?.uid())
}

#[cfg(not(target_os = "linux"))]
fn peer_uid(_stream: &UnixStream) -> io::Result<u32> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "enforcer peer identity verification requires Linux",
    ))
}

fn exchange(path: &Path, mut bytes: &[u8]) -> io::Result<Vec<u8>> {
    let deadline = Instant::now() + TIMEOUT;
    let remaining = || {
        deadline
            .checked_duration_since(Instant::now())
            .filter(|d| !d.is_zero())
            .ok_or_else(|| io::Error::from(io::ErrorKind::TimedOut))
    };
    let socket = Socket::new(Domain::UNIX, Type::STREAM, None)?;
    socket.connect_timeout(&SockAddr::unix(path)?, remaining()?)?;
    socket.peer_addr()?;
    let mut stream = UnixStream::from(OwnedFd::from(socket));
    let uid = peer_uid(&stream)?;
    if uid != 0 && uid != nix::unistd::geteuid().as_raw() {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    while !bytes.is_empty() {
        stream.set_write_timeout(Some(remaining()?))?;
        let written = stream.write(bytes)?;
        if written == 0 {
            return Err(io::ErrorKind::WriteZero.into());
        }
        bytes = &bytes[written..];
    }
    let mut reply = Vec::new();
    let mut chunk = [0; 8192];
    loop {
        stream.set_read_timeout(Some(remaining()?))?;
        let n = stream.read(&mut chunk)?;
        if n == 0 {
            return Err(io::ErrorKind::UnexpectedEof.into());
        }
        let end = chunk[..n].iter().position(|&byte| byte == b'\n');
        let len = end.unwrap_or(n);
        if reply.len() + len > MAX_FRAME || end.is_some_and(|i| i + 1 != n) {
            return Err(io::ErrorKind::InvalidData.into());
        }
        reply.extend_from_slice(&chunk[..len]);
        if end.is_some() {
            return Ok(reply);
        }
    }
}
