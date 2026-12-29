//! Serve single-use carrier offers from the holder without blocking policy traffic.

use super::{NativeSessionKernel, aw, kernel_error};
use crate::cgroup_object_channel::{CgroupObjectChannel, ObjectChannelError};
use crate::session_control::{SessionParent, failure};
use agentsight_enforcement_protocol::{
    RemoteError, SESSION_CARRIER_ABI, SESSION_CARRIER_ROWS, SESSION_CARRIER_STRIDE,
};
use libbpf_rs::{MapFlags, MapType};
use serde::Deserialize;
use socket2::{Domain, SockAddr, Socket, Type};
use std::fs;
use std::io::ErrorKind;
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::PathBuf;
use std::time::{Duration, Instant};
use uuid::Uuid;

// Mirrors struct carrier_query in cgroup_session_guard.bpf.c.
pub(super) const QUERY_SIZE: usize = 56;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Acknowledgement {
    registration_id: Uuid,
    carrier_abi: u32,
}

struct Client {
    channel: CgroupObjectChannel,
    deadline: Instant,
    registration_id: Uuid,
    map_id: u32,
    confirmation: Option<aw::Query>,
}

pub(super) struct Listener {
    socket: Socket,
    path: PathBuf,
    inode: u64,
    uid: u32,
    clients: Vec<Client>,
    discovery: Option<(CgroupObjectChannel, aw::Query)>,
}

impl Drop for Listener {
    fn drop(&mut self) {
        if fs::symlink_metadata(&self.path).is_ok_and(|meta| meta.ino() == self.inode)
            && let Err(error) = fs::remove_file(&self.path)
        {
            log::warn!("remove carrier socket: {error}");
        }
    }
}

impl Listener {
    pub(super) fn bind(path: PathBuf, uid: u32) -> Result<Self, RemoteError> {
        let parent = path
            .parent()
            .filter(|_| path.is_absolute())
            .ok_or_else(|| failure("invalid_request", "absolute carrier socket required"))?;
        let meta = fs::symlink_metadata(parent).map_err(kernel_error)?;
        // SAFETY: geteuid has no preconditions.
        if !meta.is_dir() || meta.uid() != unsafe { libc::geteuid() } || meta.mode() & 0o022 != 0 {
            return Err(failure(
                "unauthorized",
                "private carrier directory required",
            ));
        }
        let socket = Socket::new(Domain::UNIX, Type::SEQPACKET, None).map_err(kernel_error)?;
        socket.set_nonblocking(true).map_err(kernel_error)?;
        socket
            .bind(&SockAddr::unix(&path).map_err(kernel_error)?)
            .map_err(kernel_error)?;
        let listener = Self {
            socket,
            inode: fs::symlink_metadata(&path).map_err(kernel_error)?.ino(),
            path,
            uid,
            clients: Vec::new(),
            discovery: None,
        };
        // Non-root clients need write permission to connect on a read-only mount.
        fs::set_permissions(&listener.path, fs::Permissions::from_mode(0o622))
            .map_err(kernel_error)?;
        listener.socket.listen(16).map_err(kernel_error)?;
        Ok(listener)
    }

    pub(super) fn poll(
        &mut self,
        kernel: &mut NativeSessionKernel,
        live: &dyn Fn(Uuid) -> bool,
        parent: &mut SessionParent<'_>,
    ) {
        self.clients.retain_mut(|client| {
            if Instant::now() >= client.deadline {
                return false;
            }
            match client.poll_ack(kernel, live) {
                Ok(keep) => keep,
                Err(error) => {
                    log::warn!("carrier ACK rejected: {}: {}", error.code, error.message);
                    false
                }
            }
        });
        if self.clients.len() >= 8 {
            return;
        }
        match self.offer(kernel, live, parent) {
            Ok(Some(client)) => self.clients.push(client),
            Ok(None) => (),
            Err(error) => log::warn!("carrier offer rejected: {}: {}", error.code, error.message),
        }
    }

    fn offer(
        &mut self,
        kernel: &mut NativeSessionKernel,
        live: &dyn Fn(Uuid) -> bool,
        parent: &mut SessionParent<'_>,
    ) -> Result<Option<Client>, RemoteError> {
        let channel = if let Some((channel, query)) = self.discovery.take() {
            let Some(reply) = query.poll()? else {
                self.discovery = Some((channel, query));
                return Ok(None);
            };
            kernel.bind_aw(&channel, parent, reply)?;
            channel
        } else {
            let socket = match self.socket.accept() {
                Ok((socket, _)) => socket,
                Err(error) if error.kind() == ErrorKind::WouldBlock => return Ok(None),
                Err(error) => return Err(kernel_error(error)),
            };
            socket.set_nonblocking(true).map_err(kernel_error)?;
            let channel = CgroupObjectChannel::from_connected(socket.into(), self.uid)
                .map_err(kernel_error)?;
            if let Some(service) = &kernel.aw {
                if !self.clients.is_empty()
                    || kernel.instances.values().any(|instance| instance.delegated)
                {
                    return Err(failure(
                        "registration_conflict",
                        "AW carrier already offered",
                    ));
                }
                self.discovery = Some((channel, service.query()?));
                return Ok(None);
            }
            channel
        };
        // AW waits for the offer. Only the verified connector selects a registration.
        let (id, instance) = kernel.peer_registration(&channel, live)?;
        if self
            .clients
            .iter()
            .any(|client| client.registration_id == id)
        {
            return Err(failure("registration_conflict", "carrier handoff pending"));
        }
        let info = instance.carrier.info().map_err(kernel_error)?.info;
        let installed = kernel
            .map("carriers")?
            .lookup(&instance.number.to_ne_bytes(), MapFlags::ANY)
            .map_err(kernel_error)?;
        if info.id == 0
            || installed.as_deref() != Some(info.id.to_ne_bytes().as_slice())
            || info.type_ != MapType::Array as u32
            || info.key_size != 4
            || info.value_size != SESSION_CARRIER_STRIDE
            || info.max_entries != SESSION_CARRIER_ROWS
            || info.map_flags & (1 << 10) == 0
        {
            return Err(failure(
                "registration_conflict",
                "installed carrier mismatch",
            ));
        }
        kernel.delegate(id, &channel)?;
        Ok(Some(Client {
            channel,
            deadline: Instant::now() + Duration::from_secs(2),
            registration_id: id,
            map_id: info.id,
            confirmation: None,
        }))
    }
}

impl Client {
    fn poll_ack(
        &mut self,
        kernel: &mut NativeSessionKernel,
        live: &dyn Fn(Uuid) -> bool,
    ) -> Result<bool, RemoteError> {
        if let Some(query) = &self.confirmation {
            let Some(reply) = query.poll()? else {
                return Ok(true);
            };
            if kernel.peer_registration(&self.channel, live)?.0 != self.registration_id {
                return Err(failure("unauthorized", "carrier peer changed"));
            }
            kernel.verify_aw(&self.channel, self.registration_id, reply)?;
            kernel.confirm_delegation(self.registration_id, self.map_id)?;
            return Ok(false);
        }
        let (data, fds) = match self.channel.receive_packet() {
            Ok(packet) => packet,
            Err(ObjectChannelError::Io(error)) if error.kind() == ErrorKind::WouldBlock => {
                return Ok(true);
            }
            Err(ObjectChannelError::Io(error)) if error.kind() == ErrorKind::UnexpectedEof => {
                return Ok(false);
            }
            Err(error) => return Err(kernel_error(error)),
        };
        let ack: Acknowledgement = serde_json::from_slice(&data)
            .map_err(|_| failure("invalid_request", "malformed carrier ACK"))?;
        if !fds.is_empty()
            || ack.carrier_abi != SESSION_CARRIER_ABI
            || ack.registration_id != self.registration_id
            || kernel.peer_registration(&self.channel, live)?.0 != self.registration_id
        {
            return Err(failure("invalid_request", "invalid carrier ACK"));
        }
        if let Some(service) = &kernel.aw {
            self.confirmation = Some(service.query()?);
            return Ok(true);
        }
        // Both SDKs close immediately after the ACK. Readiness travels over the control plane.
        kernel.confirm_delegation(self.registration_id, self.map_id)?;
        Ok(false)
    }
}

impl NativeSessionKernel {
    fn peer_registration(
        &self,
        channel: &CgroupObjectChannel,
        live: &dyn Fn(Uuid) -> bool,
    ) -> Result<(Uuid, &super::Instance), RemoteError> {
        let number = self.peer_number(channel)?;
        self.instances
            .iter()
            .find(|(_, instance)| instance.number == number && !instance.delegated)
            .map(|(id, instance)| (*id, instance))
            .filter(|(id, _)| self.lifecycle(*id) == Some(1) && live(*id))
            .ok_or_else(|| failure("unauthorized", "carrier peer has no eligible registration"))
    }

    pub(super) fn verify_peer_hook(&self) -> Result<(), RemoteError> {
        let (socket, _peer) =
            Socket::pair(Domain::UNIX, Type::SEQPACKET, None).map_err(kernel_error)?;
        // SAFETY: geteuid only reads the holder's credentials.
        let channel =
            CgroupObjectChannel::from_connected(socket.into(), unsafe { libc::geteuid() })
                .map_err(kernel_error)?;
        // No Runtime has been registered yet. Only the hook can clear the querying TID.
        self.peer_number(&channel)?;
        Ok(())
    }

    fn peer_number(&self, channel: &CgroupObjectChannel) -> Result<u32, RemoteError> {
        let answer = self.peer_query(channel, false)?;
        Ok(u32::from_ne_bytes(
            answer[20..24].try_into().map_err(kernel_error)?,
        ))
    }

    pub(super) fn peer_query(
        &self,
        channel: &CgroupObjectChannel,
        discover: bool,
    ) -> Result<Vec<u8>, RemoteError> {
        let ns = fs::metadata("/proc/thread-self/ns/pid").map_err(kernel_error)?;
        let mut query = ns.dev().to_ne_bytes().to_vec();
        query.extend(ns.ino().to_ne_bytes());
        // SAFETY: gettid only reads the holder's current thread ID.
        query.extend((unsafe { libc::syscall(libc::SYS_gettid) } as u32).to_ne_bytes());
        query.resize(QUERY_SIZE, 0);
        query[40] = u8::from(discover);
        let map = self.map("carrier_peer")?;
        let key = 0_u32.to_ne_bytes();
        map.update(&key, &query, MapFlags::ANY)
            .map_err(kernel_error)?;
        // SO_PEERCRED synchronously invokes the LSM hook on this accepted socket.
        channel.check_peer().map_err(kernel_error)?;
        query[16..20].fill(0);
        let answer = map
            .lookup(&key, MapFlags::ANY)
            .map_err(kernel_error)?
            .filter(|bytes| bytes.len() == query.len() && bytes[..20] == query[..20])
            .ok_or_else(|| {
                failure(
                    "unsupported_environment",
                    "BPF LSM socket_getsockopt callback did not run",
                )
            })?;
        Ok(answer)
    }
}
