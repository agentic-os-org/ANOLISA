//! Select exactly one carrier transport from the private deployment configuration.
use super::{NativeSessionKernel, SessionInstanceProof, kernel_error};
use crate::cgroup_object_channel::CgroupObjectChannel;
use crate::session_control::{SessionKernel, failure};
use agentsight_enforcement_protocol::{RemoteError, SESSION_CARRIER_ABI, SessionInstanceStatus};
use serde::Deserialize;
use std::fs::OpenOptions;
use std::io::Read;
use std::os::fd::{FromRawFd, OwnedFd};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::time::Duration;
use uuid::Uuid;

#[derive(Deserialize)]
#[serde(deny_unknown_fields, untagged)]
enum Deployment {
    Automatic {
        runtime_uid: u32,
        carrier_socket: std::path::PathBuf,
        aw_socket: std::path::PathBuf,
        aw_target: String,
        managed_directories: Vec<String>,
    },
    Direct {
        instances: Vec<SessionInstanceProof>,
        runtime_uid: u32,
        carrier_socket: std::path::PathBuf,
    },
    Fixture {
        instances: Vec<SessionInstanceProof>,
        bootstrap_uid: u32,
    },
}

/// 接收者须核对实例、namespace 和 Map 对象后确认，不以连接成功代替交付。
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Acknowledgement {
    registration_id: Uuid,
    carrier_abi: u32,
    map_id: u32,
}

impl NativeSessionKernel {
    /// Enable the configured private listener or the preconnected test fixture.
    /// Ignore shared deployment settings unless the holder explicitly opts in.
    pub fn from_deployment_env() -> Result<Option<Self>, RemoteError> {
        if !crate::session_control::deployment_enabled()? {
            return Ok(None);
        }
        let fd = std::env::var_os("AGENTSIGHT_SESSION_BOOTSTRAP_FD");
        let config = std::env::var_os("AGENTSIGHT_SESSION_CONFIG")
            .filter(|path| !path.is_empty())
            .ok_or_else(|| {
                failure(
                    "invalid_request",
                    "AGENTSIGHT_SESSION_ENABLED requires AGENTSIGHT_SESSION_CONFIG",
                )
            })?;
        let mut file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_CLOEXEC | libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(config)
            .map_err(kernel_error)?;
        let metadata = file.metadata().map_err(kernel_error)?;
        if !metadata.is_file()
            || metadata.uid() != unsafe { libc::geteuid() }
            || metadata.mode() & 0o077 != 0
            || metadata.nlink() != 1
            || metadata.len() > 131072
        {
            return Err(failure(
                "unauthorized",
                "private owned session configuration <=128KiB required",
            ));
        }
        let mut bytes = Vec::new();
        file.by_ref()
            .take(131073)
            .read_to_end(&mut bytes)
            .map_err(kernel_error)?;
        if bytes.len() > 131072 {
            return Err(failure(
                "capacity_exceeded",
                "session configuration grew beyond limit",
            ));
        }
        let deployment: Deployment = serde_json::from_slice(&bytes).map_err(kernel_error)?;
        let (instances, bootstrap_uid) = match deployment {
            Deployment::Automatic {
                runtime_uid,
                carrier_socket,
                aw_socket,
                aw_target,
                managed_directories,
            } => {
                if fd.is_some() {
                    return Err(failure(
                        "invalid_request",
                        "automatic carrier cannot use a bootstrap FD",
                    ));
                }
                let service = super::aw::Service::open(
                    &aw_socket,
                    runtime_uid,
                    aw_target,
                    managed_directories,
                )?;
                let mut kernel = Self::load_guard(Vec::new(), true)?;
                kernel.verify_peer_hook()?;
                kernel.aw = Some(service);
                kernel.listener =
                    Some(super::carrier::Listener::bind(carrier_socket, runtime_uid)?);
                return Ok(Some(kernel));
            }
            Deployment::Direct {
                instances,
                runtime_uid,
                carrier_socket,
            } => {
                if fd.is_some() || instances.is_empty() {
                    return Err(failure(
                        "invalid_request",
                        "direct carrier requires trusted instances and no bootstrap FD",
                    ));
                }
                let mut kernel = Self::load_guard(instances, true)?;
                kernel.verify_peer_hook()?;
                kernel.listener =
                    Some(super::carrier::Listener::bind(carrier_socket, runtime_uid)?);
                return Ok(Some(kernel));
            }
            Deployment::Fixture {
                instances,
                bootstrap_uid,
            } => (instances, bootstrap_uid),
        };
        let fd: i32 = fd
            .and_then(|value| value.into_string().ok())
            .and_then(|value| value.parse().ok())
            .filter(|fd| *fd >= 4)
            .ok_or_else(|| failure("invalid_request", "dedicated bootstrap FD >=4 required"))?;
        if instances.is_empty() {
            return Err(failure(
                "invalid_request",
                "session configuration has no instances",
            ));
        }
        // SAFETY: 环境只代表启动器专门委托的 FD；先验证并设置 CLOEXEC，再唯一接管。
        if unsafe { libc::fcntl(fd, libc::F_GETFD) } < 0 {
            return Err(kernel_error(std::io::Error::last_os_error()));
        }
        if unsafe { libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC) } < 0 {
            return Err(kernel_error(std::io::Error::last_os_error()));
        }
        let channel =
            CgroupObjectChannel::from_connected(unsafe { OwnedFd::from_raw_fd(fd) }, bootstrap_uid)
                .map_err(kernel_error)?;
        channel
            .set_timeout(Duration::from_secs(1))
            .map_err(kernel_error)?;
        let mut kernel = Self::load(instances)?;
        kernel.bootstrap = Some(channel);
        Ok(Some(kernel))
    }

    pub(super) fn complete_registration(
        &mut self,
        id: Uuid,
    ) -> Result<SessionInstanceStatus, RemoteError> {
        let delegated = self
            .instances
            .get(&id)
            .ok_or_else(|| failure("not_found", "unknown instance"))?
            .delegated;
        if !delegated && let Some(channel) = &self.bootstrap {
            self.delegate(id, channel)?;
            let (bytes, descriptors) = channel.receive_packet().map_err(kernel_error)?;
            if !descriptors.is_empty() {
                return Err(failure(
                    "invalid_request",
                    "carrier acknowledgement must not include descriptors",
                ));
            }
            let ack: Acknowledgement = serde_json::from_slice(&bytes).map_err(kernel_error)?;
            if ack.registration_id != id || ack.carrier_abi != SESSION_CARRIER_ABI {
                return Err(failure(
                    "registration_conflict",
                    "carrier acknowledgement instance or ABI mismatch",
                ));
            }
            self.confirm_delegation(id, ack.map_id)?;
        }
        let mut status = self
            .instances
            .get(&id)
            .ok_or_else(|| failure("not_found", "unknown instance"))?
            .status
            .clone();
        status.coverage_ready = self.instance_ready(id);
        Ok(status)
    }
}
