//! `SkillFS` compatibility boundary: authenticated notify, configured resolver and one background worker.

mod auth;
mod resolver;
#[cfg(all(test, target_os = "linux"))]
mod tests;
use crate::skill_worker::{Queue, SkillWorker};

use asc_action_types::CallerIdentity;
use asc_capability_skill_sec::executor::SkillEnvironment;
use asc_capability_skill_sec::{SkillIdentity, SkillRoot, SkillSecError};
#[cfg(all(test, target_os = "linux"))]
use asc_daemon_core::ActionService;
use asc_daemon_handler::DaemonDispatcher;
use asc_daemon_service::{
    ConnectionSession, DispatchError, DispatchRequest, PeerCredentials, RequestDispatcher,
    ResponseDisposition, SESSION_FRAME_BYTES, SessionStep,
};
use auth::{Frame, NOTIFY_CLIENT, NOTIFY_SERVER};
use serde::Deserialize;
use serde_json::{Value, json};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Instant;

/// Root-owned configuration for `SkillFS` mounts sharing the daemon's public socket.
#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct SkillFsConfig {
    /// Separate HMAC secret; never the `SkillSec` signing key.
    pub auth_key_file: PathBuf,
    /// Explicit canonical/live bindings, authenticated by the configured kernel UID.
    pub mounts: Vec<Mount>,
}

/// One `SkillFS` instance and its shared backing directory.
#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Mount {
    /// Private `SkillFS` control endpoint, owned by `peer_uid`.
    pub control_socket: PathBuf,
    /// Canonical identity prefix exposed to consumers.
    pub canonical_root: PathBuf,
    /// Physical backing prefix visible to the root daemon.
    pub live_root: PathBuf,
    /// Kernel UID of the `SkillFS` process, used in both directions.
    pub peer_uid: u32,
}

/// Serialized acceptance payload that must fit one session response frame.
///
/// [`SESSION_FRAME_BYTES`] bounds every frame of the authenticated session
/// exchange, and the `SkillFS` client applies the same 64 KiB cap to the
/// response it accepts. The LF delimiter appended on the wire reserves one
/// byte of the budget.
const NOTIFY_RESPONSE_BUDGET_BYTES: usize = SESSION_FRAME_BYTES - 1;

/// Errors at the authenticated transport and configured mapping boundary.
#[derive(Debug, thiserror::Error)]
pub enum SkillFsError {
    /// Invalid peer, handshake or business-frame authentication.
    #[error("SkillFS authentication failed")]
    Authentication,
    /// Bounded control call expired.
    #[error("SkillFS control deadline exceeded")]
    Timeout,
    /// Invalid configuration or resolver response.
    #[error("SkillFS: {0}")]
    Invalid(&'static str),
    /// The integration is unsupported or the worker cannot currently admit a notification.
    #[error("SkillFS: {0}")]
    Unavailable(&'static str),
    /// Socket or filesystem failure.
    #[error("SkillFS I/O: {0}")]
    Io(#[from] std::io::Error),
    /// Invalid bounded JSON.
    #[error("SkillFS JSON: {0}")]
    Json(#[from] serde_json::Error),
    /// Canonical identity or physical directory validation failed.
    #[error(transparent)]
    Guard(#[from] SkillSecError),
}

impl From<rustix::io::Errno> for SkillFsError {
    fn from(error: rustix::io::Errno) -> Self {
        Self::Io(error.into())
    }
}
impl From<std::io::ErrorKind> for SkillFsError {
    fn from(error: std::io::ErrorKind) -> Self {
        Self::Io(error.into())
    }
}

/// Authentication resources sharing the daemon-owned `SkillSec` queue.
pub struct SkillFsBridge {
    resolver: Arc<resolver::Resolver>,
    queue: Arc<Queue>,
}

impl SkillFsBridge {
    /// Validates mount bindings and loads resources before registering the application runtime.
    ///
    /// # Errors
    /// Rejects non-Linux platforms, overlapping roots and unsafe keys.
    pub fn prepare(config: SkillFsConfig, worker: &SkillWorker) -> Result<Self, SkillFsError> {
        if !cfg!(target_os = "linux") {
            return Err(SkillFsError::Unavailable(
                "SkillFS integration requires Linux",
            ));
        }
        validate_config(&config)?;
        let secret = resolver::load_secret(&config.auth_key_file)?;
        Ok(Self {
            resolver: Arc::new(resolver::Resolver {
                mounts: config.mounts,
                secret,
            }),
            queue: worker.queue.clone(),
        })
    }

    /// Supplies resolution and health resources without retaining the worker or application.
    #[must_use]
    pub fn environment(&self) -> Arc<dyn SkillEnvironment> {
        Arc::new(Environment {
            resolver: self.resolver.clone(),
            queue: self.queue.clone(),
        })
    }

    /// Resolves source/live aliases before taking a Skill lock; never falls back inside a mount.
    ///
    /// # Errors
    /// Rejects unavailable/untrusted peers, incompatible mappings and stale directory identities.
    pub fn resolve(
        &self,
        identity: &SkillIdentity,
        deadline: Instant,
    ) -> Result<SkillRoot, SkillSecError> {
        self.resolver
            .resolve(identity, deadline)
            .map_err(|e| SkillSecError::Integrity(e.to_string()))
    }

    /// Bounded operational counters; accepting a notify does not mean activation has finished.
    pub fn status(&self) -> Value {
        self.queue.status()
    }

    pub(crate) fn start_session(
        &self,
        peer: PeerCredentials,
        payload: &[u8],
    ) -> Result<Option<asc_daemon_service::StartedSession>, DispatchError> {
        let is_auth = serde_json::from_slice::<Value>(payload)
            .ok()
            .is_some_and(|v| v.get("type").is_some());
        if !is_auth {
            return Ok(None);
        }
        let begin = || -> Result<_, SkillFsError> {
            Frame::parse(payload, "auth.init")?;
            if !self
                .resolver
                .mounts
                .iter()
                .any(|m| m.peer_uid == peer.uid())
            {
                return Err(SkillFsError::Authentication);
            }
            let nonce = auth::nonce()?;
            Ok((
                Session {
                    resolver: self.resolver.clone(),
                    queue: self.queue.clone(),
                    peer,
                    nonce,
                    state: State::Proof,
                },
                SessionStep {
                    responses: vec![Frame::encode("auth.challenge", Some(&nonce), None)],
                    complete: false,
                },
            ))
        };
        let (session, step) = begin().map_err(|_| DispatchError)?;
        Ok(Some((Box::new(session), step)))
    }
}

struct Environment {
    resolver: Arc<resolver::Resolver>,
    queue: Arc<Queue>,
}
impl SkillEnvironment for Environment {
    fn manages(&self, identity: &SkillIdentity) -> bool {
        self.resolver.manages(identity)
    }
    fn owner_uid(&self, identity: &SkillIdentity) -> Option<u32> {
        self.resolver.owner_uid(identity)
    }
    fn resolve(
        &self,
        identity: &SkillIdentity,
        deadline: Instant,
    ) -> Result<SkillRoot, SkillSecError> {
        // Preserve per-Skill errors and committed rotation cleanup without falling back
        // to the mounted visible directory: this handle refuses all filesystem I/O.
        Ok(self
            .resolver
            .resolve(identity, deadline)
            .unwrap_or_else(|error| SkillRoot::unavailable(identity.clone(), error.to_string())))
    }
    fn status(&self) -> Option<Value> {
        Some(self.queue.status())
    }
}

/// Adds authenticated notify sessions to the ordinary request dispatcher on one socket.
pub struct SkillFsDispatcher {
    ordinary: DaemonDispatcher,
    bridge: Option<Arc<SkillFsBridge>>,
}
impl SkillFsDispatcher {
    /// Composes the two protocols using the transport's existing session boundary.
    #[must_use]
    pub fn new(ordinary: DaemonDispatcher, bridge: Option<Arc<SkillFsBridge>>) -> Self {
        Self { ordinary, bridge }
    }
}
impl RequestDispatcher for SkillFsDispatcher {
    fn is_administrator(&self, peer: PeerCredentials) -> bool {
        self.ordinary.is_administrator(peer)
    }

    fn start_session(
        &self,
        peer: PeerCredentials,
        payload: &[u8],
    ) -> Result<Option<asc_daemon_service::StartedSession>, DispatchError> {
        self.bridge
            .as_ref()
            .map_or(Ok(None), |bridge| bridge.start_session(peer, payload))
    }
    fn dispatch_timeout(&self, payload: &[u8]) -> Option<std::time::Duration> {
        self.ordinary.dispatch_timeout(payload)
    }
    fn dispatch_options(&self, payload: &[u8]) -> asc_daemon_service::DispatchOptions {
        self.ordinary.dispatch_options(payload)
    }
    fn dispatch(
        &self,
        request: DispatchRequest,
        response: &mut dyn std::io::Write,
    ) -> Result<ResponseDisposition, DispatchError> {
        self.ordinary.dispatch(request, response)
    }
}

impl From<asc_action_types::SkillSecInputError> for SkillFsError {
    fn from(error: asc_action_types::SkillSecInputError) -> Self {
        Self::Guard(error.into())
    }
}

fn validate_config(config: &SkillFsConfig) -> Result<(), SkillFsError> {
    SkillIdentity::new(&config.auth_key_file)?;
    if config.mounts.is_empty() || config.mounts.len() > 64 {
        return Err(SkillFsError::Invalid("configure 1..64 mounts"));
    }
    let mut prefixes: Vec<&Path> = Vec::new();
    for mount in &config.mounts {
        SkillIdentity::new(&mount.control_socket)?;
        // An ordinary (non-in-place) mount exposes its source directly through shared_path.
        if mount.canonical_root != mount.live_root
            && (mount.canonical_root.starts_with(&mount.live_root)
                || mount.live_root.starts_with(&mount.canonical_root))
        {
            return Err(SkillFsError::Invalid(
                "mount roots must be equal or disjoint",
            ));
        }
        for path in [&mount.canonical_root, &mount.live_root] {
            SkillIdentity::new(path)?;
            if prefixes
                .iter()
                .any(|other| path.starts_with(other) || other.starts_with(path))
            {
                return Err(SkillFsError::Invalid(
                    "roots belonging to different mounts must not overlap",
                ));
            }
        }
        prefixes.extend([mount.canonical_root.as_path(), mount.live_root.as_path()]);
    }
    Ok(())
}

enum State {
    Proof,
    Payload,
    Tag(Vec<u8>),
    Complete,
}
struct Session {
    resolver: Arc<resolver::Resolver>,
    queue: Arc<Queue>,
    peer: PeerCredentials,
    nonce: [u8; 32],
    state: State,
}
impl ConnectionSession for Session {
    fn advance(&mut self, payload: &[u8]) -> Result<SessionStep, DispatchError> {
        self.advance_authenticated(payload)
            .map_err(|_| DispatchError)
    }
}
impl Session {
    fn advance_authenticated(&mut self, payload: &[u8]) -> Result<SessionStep, SkillFsError> {
        let state = std::mem::replace(&mut self.state, State::Complete);
        match state {
            State::Proof => {
                let proof = Frame::parse(payload, "auth.proof")?.proof()?;
                auth::verify(
                    &self.resolver.secret,
                    NOTIFY_CLIENT,
                    &self.nonce,
                    None,
                    &proof,
                )?;
                let tag = auth::sign(&self.resolver.secret, NOTIFY_SERVER, &self.nonce, None);
                self.state = State::Payload;
                Ok(SessionStep {
                    responses: vec![Frame::encode("auth.ok", None, Some(tag.as_ref()))],
                    complete: false,
                })
            }
            State::Payload => {
                self.state = State::Tag(payload.to_vec());
                Ok(SessionStep {
                    responses: Vec::new(),
                    complete: false,
                })
            }
            State::Tag(request) => {
                let tag = Frame::parse(payload, "auth.frame")?.proof()?;
                auth::verify(
                    &self.resolver.secret,
                    NOTIFY_CLIENT,
                    &self.nonce,
                    Some(&request),
                    &tag,
                )?;
                let (id, result) = match serde_json::from_slice::<Notify>(&request) {
                    Ok(notify) => (Some(notify.id.clone()), self.enqueue(notify)),
                    Err(_) => (
                        None,
                        Err(SkillFsError::Invalid("invalid SkillFS notify v2 request")),
                    ),
                };
                let response = notify_response(id.as_deref(), result);
                let bytes = bounded_response_bytes(response)?;
                let tag = auth::sign(
                    &self.resolver.secret,
                    NOTIFY_SERVER,
                    &self.nonce,
                    Some(&bytes),
                );
                Ok(SessionStep {
                    responses: vec![bytes, Frame::encode("auth.frame", None, Some(tag.as_ref()))],
                    complete: true,
                })
            }
            State::Complete => Err(SkillFsError::Authentication),
        }
    }

    fn enqueue(&self, notify: Notify) -> Result<Value, SkillFsError> {
        if notify.method != "skill_ledger.skillfs_notify_change"
            || notify.id.len() > 128
            || notify.params.schema_version != 2
            || !(1..=120_000).contains(&notify.timeout_ms)
            || !notify.trace_context.is_object()
            || notify.params.paths.len() > 64
            || ![
                "mkdir",
                "create",
                "write",
                "rename",
                "unlink",
                "rmdir",
                "setattr",
                "truncate",
                "reconcile",
            ]
            .contains(&notify.params.event_kind.as_str())
        {
            return Err(SkillFsError::Invalid("unsupported notify envelope"));
        }
        self.resolver.notify_identity(
            &notify.params.canonical_skill_dir,
            self.peer.uid(),
            &notify.params.skill_id,
        )?;
        for path in &notify.params.paths {
            if path.is_empty()
                || path.len() > 4096
                || path.contains('\0')
                || path.starts_with('/')
                || path.split('/').any(|p| matches!(p, "" | "." | ".."))
            {
                return Err(SkillFsError::Invalid("invalid notify relative path"));
            }
        }
        let ignored = !notify.params.paths.is_empty()
            && notify
                .params
                .paths
                .iter()
                .all(|p| p.split('/').next() == Some(".skill-meta"));
        let mut paths = notify.params.paths;
        paths.sort();
        paths.dedup();
        let skill = json!({
            "canonicalSkillDir":notify.params.canonical_skill_dir.path(),
            "skillName":notify.params.canonical_skill_dir.name(),
            "reportedSkillId":notify.params.skill_id,
            "eventKinds":[notify.params.event_kind],
            "paths":paths,
        });
        if ignored {
            return Ok(json!({"schemaVersion":2,"accepted":true,"ignored":true,
                "reason":"metadata-only change","skill":skill}));
        }
        let newly_queued = self.queue.enqueue(
            notify.params.canonical_skill_dir,
            CallerIdentity {
                uid: self.peer.uid(),
                gid: self.peer.gid(),
                pid: self.peer.pid(),
            },
        )?;
        Ok(
            json!({"schemaVersion":2,"accepted":true,"ignored":false,"queued":true,"coalesced":!newly_queued,"skill":skill}),
        )
    }
}

fn notify_response(id: Option<&str>, result: Result<Value, SkillFsError>) -> Value {
    // Keep the V1 response envelope; the request id remains daemon-owned.
    let mut response = json!({"request_id":uuid::Uuid::new_v4().to_string(),
        "ok":true,"data":{},"stdout":"","stderr":"","exit_code":0});
    if let Some(id) = id {
        response["id"] = id.into();
    }
    match result {
        Ok(data) => response["data"] = data,
        Err(error) => {
            let code = if matches!(error, SkillFsError::Unavailable(_)) {
                "unavailable"
            } else {
                "bad_request"
            };
            let message = error.to_string();
            response["ok"] = false.into();
            response["exit_code"] = 1.into();
            response["stderr"] = message.clone().into();
            response["error"] = json!({"code":code,"message":message});
        }
    }
    response
}

/// Serializes one notify response, degrading the diagnostic `skill` echo
/// when it would not fit the session's response frame.
///
/// The queue has already committed the notify when the response is built,
/// so an oversized echo must not cost the peer its acceptance: the `SkillFS`
/// client validates only `ok`, `data.schemaVersion` and `data.accepted`,
/// which always fit. The `paths` array is dropped first (replaced by the
/// omitted count); a still-oversized echo (an unbounded canonical path or
/// skill id) drops the whole `skill` object.
fn bounded_response_bytes(mut response: Value) -> Result<Vec<u8>, SkillFsError> {
    let mut bytes = serde_json::to_vec(&response)?;
    if bytes.len() > NOTIFY_RESPONSE_BUDGET_BYTES {
        if let Some(skill) = response
            .get_mut("data")
            .and_then(Value::as_object_mut)
            .and_then(|data| data.get_mut("skill"))
            .and_then(Value::as_object_mut)
        {
            let omitted = skill
                .get("paths")
                .and_then(Value::as_array)
                .map_or(0, <Vec<Value>>::len);
            skill.remove("paths");
            skill.insert("pathsOmitted".to_owned(), json!(omitted));
        }
        bytes = serde_json::to_vec(&response)?;
    }
    if bytes.len() > NOTIFY_RESPONSE_BUDGET_BYTES {
        if let Some(data) = response.get_mut("data").and_then(Value::as_object_mut) {
            data.remove("skill");
        }
        bytes = serde_json::to_vec(&response)?;
    }
    Ok(bytes)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Notify {
    id: String,
    method: String,
    params: Change,
    #[serde(default = "empty_object")]
    trace_context: Value,
    #[serde(default = "notify_timeout")]
    timeout_ms: u64,
}
fn empty_object() -> Value {
    json!({})
}
fn notify_timeout() -> u64 {
    5000
}
#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Change {
    schema_version: u32,
    canonical_skill_dir: SkillIdentity,
    skill_id: String,
    event_kind: String,
    paths: Vec<String>,
}

#[cfg(all(test, not(target_os = "linux")))]
mod unsupported_platform_tests {
    use super::{SkillFsBridge, SkillFsConfig, SkillFsError, SkillWorker};

    #[test]
    fn prepare_rejects_platform_before_validating_configuration() {
        let config = SkillFsConfig {
            auth_key_file: "/unused-skillfs-key".into(),
            mounts: Vec::new(),
        };
        assert!(matches!(
            SkillFsBridge::prepare(config, &SkillWorker::default()),
            Err(SkillFsError::Unavailable(
                "SkillFS integration requires Linux"
            ))
        ));
    }
}
