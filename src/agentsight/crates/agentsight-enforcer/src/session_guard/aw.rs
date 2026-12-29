//! Match one admitted AW SDK application to the kernel's live carrier peer.

use super::{NativeSessionKernel, SessionInstanceProof, kernel_error, word64};
use crate::cgroup_object_channel::CgroupObjectChannel;
use crate::session_control::{SessionKernel, SessionParent, failure};
use agentsight_enforcement_protocol::RemoteError;
use serde::Deserialize;
use std::path::Path;
use std::sync::{Arc, mpsc};
use std::time::{Duration, Instant};
use uuid::Uuid;

mod transport;

const VERSION: &str = "aw-service/v1alpha7";

pub(super) struct Service {
    endpoint: Arc<transport::Endpoint>,
    uid: u32,
    target: String,
    directories: Vec<String>,
    binding: Option<Binding>,
}

#[derive(Deserialize)]
pub(super) struct Reply {
    api_version: String,
    identity: Identity,
    error: serde_json::Value,
    result: Status,
}

#[derive(Deserialize)]
struct Identity {
    generation: Uuid,
}

#[derive(Deserialize)]
struct Status {
    instances: Vec<Application>,
}

#[derive(Deserialize)]
struct Application {
    target: String,
    parent_instance_id: serde_json::Value,
    instance_id: String,
    adapter: String,
    entrypoint: String,
    sdk_availability: Option<String>,
    ready: bool,
    process: Option<Process>,
}

#[derive(Deserialize)]
struct Process {
    alive: bool,
    pid: u32,
    uid: u32,
    pid_namespace: String,
    start_ticks: String,
}

struct Binding {
    generation: Uuid,
    instance: String,
    registration: Uuid,
    proof: SessionInstanceProof,
}

struct Peer {
    start: u64,
    memory_id: u64,
    tgid: u32,
    pid: u32,
    namespace: u32,
    level: u32,
}

impl Reply {
    fn verify(self, target: &str, uid: u32, peer: &Peer) -> Result<(Uuid, String), RemoteError> {
        let mut roots = self
            .result
            .instances
            .into_iter()
            .filter(|app| app.target == target && app.parent_instance_id.is_null());
        let root = roots
            .next()
            .filter(|_| roots.next().is_none())
            .ok_or_else(|| failure("unauthorized", "AW target requires one root instance"))?;
        let process = root
            .process
            .ok_or_else(|| failure("unauthorized", "missing AW process"))?;
        if self.api_version != VERSION || !self.error.is_null() || self.identity.generation.is_nil()
            || !root.ready || root.adapter != "sdk" || root.entrypoint != "application"
            || root.sdk_availability.as_deref() != Some("required")
            || root.instance_id.len() != 64 || !root.instance_id.bytes().all(|b| b.is_ascii_hexdigit())
            || !process.alive || process.uid != uid || process.pid != peer.pid
            || process.pid_namespace != format!("pid:[{}]", peer.namespace)
            // x86_64 procfs exposes USER_HZ=100. Never reconstruct the BPF key from ticks.
            || process.start_ticks != (peer.start / 10_000_000).to_string()
        {
            return Err(failure(
                "unauthorized",
                "AW status does not match the live carrier peer",
            ));
        }
        Ok((self.identity.generation, root.instance_id))
    }
}

// Keep slow AW IO off the holder's control loop. Only one query is in
// flight per automatic listener, and no worker owns kernel state.
pub(super) struct Query {
    answers: mpsc::Receiver<Result<Reply, RemoteError>>,
    deadline: Instant,
}

impl Query {
    pub(super) fn poll(&self) -> Result<Option<Reply>, RemoteError> {
        if Instant::now() >= self.deadline {
            return Err(failure("target_stale", "AW status expired"));
        }
        match self.answers.try_recv() {
            Ok(result) => result.map(Some),
            Err(mpsc::TryRecvError::Empty) => Ok(None),
            Err(mpsc::TryRecvError::Disconnected) => {
                Err(failure("target_stale", "AW query stopped"))
            }
        }
    }
}

impl Service {
    pub(super) fn query(&self) -> Result<Query, RemoteError> {
        let endpoint = self.endpoint.clone();
        let (send, answers) = mpsc::sync_channel(1);
        std::thread::Builder::new()
            .name("aw-status".into())
            .spawn(move || {
                let _ = send.send(endpoint.status());
            })
            .map_err(kernel_error)?;
        Ok(Query {
            answers,
            deadline: Instant::now() + Duration::from_millis(500),
        })
    }

    pub(super) fn open(
        path: &Path,
        uid: u32,
        target: String,
        directories: Vec<String>,
    ) -> Result<Self, RemoteError> {
        SessionInstanceProof::validate_directories(&directories)?;
        if target.trim().is_empty() || target.chars().any(char::is_control) {
            return Err(failure("invalid_request", "AW target required"));
        }
        Ok(Self {
            endpoint: Arc::new(transport::Endpoint::open(path, uid)?),
            uid,
            target,
            directories,
            binding: None,
        })
    }
}

impl NativeSessionKernel {
    fn aw_peer(&self, channel: &CgroupObjectChannel) -> Result<Peer, RemoteError> {
        let data = self.peer_query(channel, true)?;
        let field = |i: usize| -> Result<u32, RemoteError> {
            Ok(u32::from_ne_bytes(
                data[i..i + 4].try_into().map_err(kernel_error)?,
            ))
        };
        let peer = Peer {
            start: word64(&data[24..32])?,
            memory_id: word64(&data[32..40])?,
            tgid: field(40)?,
            pid: field(44)?,
            namespace: field(48)?,
            level: field(52)?,
        };
        if peer.pid == 0
            || peer.tgid == 0
            || peer.memory_id == 0
            || peer.start == 0
            || peer.namespace == 0
            || peer.level >= 32
        {
            return Err(failure(
                "unauthorized",
                "incomplete kernel carrier identity",
            ));
        }
        Ok(peer)
    }

    pub(super) fn bind_aw(
        &mut self,
        channel: &CgroupObjectChannel,
        parent: &mut SessionParent<'_>,
        reply: Reply,
    ) -> Result<(), RemoteError> {
        let peer = self.aw_peer(channel)?;
        let (target, view) = parent(peer.memory_id)?;
        let id = target.registration_id;
        let service = self
            .aw
            .as_mut()
            .ok_or_else(|| failure("internal_error", "AW endpoint missing"))?;
        if service.binding.is_some() {
            return self.verify_aw(channel, id, reply);
        }
        let (generation, instance) = reply.verify(&service.target, service.uid, &peer)?;
        let key = Uuid::new_v4();
        let proof = SessionInstanceProof {
            instance_key: key,
            cgroup_id: target.cgroup_id,
            hierarchy: target.hierarchy,
            kernel_boot_id: target.kernel_boot_id,
            kernel_pid: peer.tgid,
            start_boottime_ns: peer.start,
            pid_namespace_inode: peer.namespace.into(),
            pid_namespace_level: peer.level,
            managed_directories: service.directories.clone(),
        };
        // Never switch to a different lifetime after a partial kernel installation.
        service.binding = Some(Binding {
            generation,
            instance,
            registration: id,
            proof: proof.clone(),
        });
        self.provide_target(target, view)?;
        self.configure_instance(proof)?;
        self.new_registration = Some(self.register_instance(id, key)?);
        Ok(())
    }

    pub(super) fn verify_aw(
        &self,
        channel: &CgroupObjectChannel,
        id: Uuid,
        reply: Reply,
    ) -> Result<(), RemoteError> {
        let service = self
            .aw
            .as_ref()
            .ok_or_else(|| failure("internal_error", "AW endpoint missing"))?;
        let binding = service
            .binding
            .as_ref()
            .ok_or_else(|| failure("unauthorized", "AW binding missing"))?;
        let peer = self.aw_peer(channel)?;
        if binding.registration != id
            || binding.proof.kernel_pid != peer.tgid
            || binding.proof.start_boottime_ns != peer.start
            || binding.proof.cgroup_id.get() != peer.memory_id
            || binding.proof.pid_namespace_inode != u64::from(peer.namespace)
            || binding.proof.pid_namespace_level != peer.level
        {
            return Err(failure("registration_conflict", "AW peer changed"));
        }
        let (generation, instance) = reply.verify(&service.target, service.uid, &peer)?;
        if generation != binding.generation || instance != binding.instance {
            return Err(failure(
                "registration_conflict",
                "AW instance changed during handoff",
            ));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{Value, json};

    fn status() -> Value {
        json!({
            "api_version":VERSION, "error":null, "identity":{"generation":Uuid::new_v4()},
            "result":{"instances":[{
                "target":"app", "parent_instance_id":null, "instance_id":"a".repeat(64),
                "adapter":"sdk", "entrypoint":"application", "sdk_availability":"required",
                "ready":true, "process":{"alive":true, "uid":1000, "pid":31,
                "pid_namespace":"pid:[41]", "start_ticks":"123"}
            }]}
        })
    }

    fn admitted(value: Value) -> bool {
        let peer = Peer {
            tgid: 1024,
            pid: 31,
            namespace: 41,
            level: 1,
            start: 1_239_999_999,
            memory_id: 345,
        };
        serde_json::from_value::<Reply>(value)
            .is_ok_and(|reply| reply.verify("app", 1000, &peer).is_ok())
    }

    #[test]
    fn require_one_root_and_ignore_child_tasks() {
        let mut reply = status();
        let root = reply["result"]["instances"][0].clone();
        let mut child = root.clone();
        child["parent_instance_id"] = root["instance_id"].clone();
        child["instance_id"] = json!("b".repeat(64));
        reply["result"]["instances"] = json!([child.clone(), root.clone()]);
        assert!(admitted(reply.clone()));
        reply["result"]["instances"] = json!([child]);
        assert!(!admitted(reply.clone()));
        reply["result"]["instances"] = json!([root.clone(), root]);
        assert!(!admitted(reply));
    }

    #[test]
    fn reject_incomplete_stale_or_unrelated_status() {
        for (field, value) in [
            ("/api_version", json!("aw-service/v1alpha6")),
            ("/identity/generation", json!(Uuid::nil())),
            ("/error", json!({"code":"unavailable"})),
            ("/result/instances/0/ready", json!(false)),
            ("/result/instances/0/target", json!("other")),
            ("/result/instances/0/adapter", json!("other")),
            ("/result/instances/0/entrypoint", json!("other")),
            ("/result/instances/0/sdk_availability", json!("optional")),
            ("/result/instances/0/instance_id", json!("")),
            ("/result/instances/0/process", Value::Null),
            ("/result/instances/0/process/alive", json!(false)),
            ("/result/instances/0/process/uid", json!(1001)),
            ("/result/instances/0/process/pid", json!(1024)),
            (
                "/result/instances/0/process/pid_namespace",
                json!("pid:[42]"),
            ),
            ("/result/instances/0/process/start_ticks", json!("124")),
        ] {
            let mut reply = status();
            *reply.pointer_mut(field).unwrap() = value;
            assert!(!admitted(reply), "{field}");
        }
        let mut reply = status();
        reply["result"]["instances"][0]
            .as_object_mut()
            .unwrap()
            .remove("parent_instance_id");
        assert!(!admitted(reply));
    }
}
