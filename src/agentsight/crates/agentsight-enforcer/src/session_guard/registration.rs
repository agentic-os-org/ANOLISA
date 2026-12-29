//! 实例和真实目录引用的有界登记；准备失败的域/对象不提前复用。
use super::{Instance, NativeSessionKernel, inspect_file_objects, kernel_error, object_key};
use crate::session_control::failure;
use agentsight_enforcement_protocol::*;
use libbpf_rs::{MapFlags, MapHandle, MapType, libbpf_sys};
use std::os::fd::{AsFd, AsRawFd};
use uuid::Uuid;

impl NativeSessionKernel {
    pub(super) fn register_instance(
        &mut self,
        registration_id: Uuid,
        key: Uuid,
    ) -> Result<SessionInstanceStatus, RemoteError> {
        let proof = self
            .proofs
            .get(&key)
            .ok_or_else(|| {
                failure(
                    "target_identity_unavailable",
                    "trusted session instance proof missing",
                )
            })?
            .clone();
        if let Some(existing) = self
            .instances
            .values()
            .find(|value| value.status.instance_key == key)
        {
            if existing.status.registration_id != registration_id {
                return Err(failure(
                    "registration_conflict",
                    "session instance belongs to another registration",
                ));
            }
            return self.complete_registration(registration_id);
        }
        if self
            .bound_registrations
            .get(&registration_id)
            .is_some_and(|bound| *bound != key)
        {
            return Err(failure(
                "registration_conflict",
                "container registration already belongs to a Runtime lifetime",
            ));
        }
        let target = self.targets.get(&registration_id).ok_or_else(|| {
            failure(
                "target_identity_unavailable",
                "trusted session file view missing",
            )
        })?;
        if proof.cgroup_id != target.target.cgroup_id
            || proof.hierarchy != target.target.hierarchy
            || proof.kernel_boot_id != target.target.kernel_boot_id
        {
            return Err(failure(
                "registration_conflict",
                "session instance is not in this registered root",
            ));
        }
        if self.instances.values().any(|value| {
            value.proof.kernel_pid == proof.kernel_pid
                && value.proof.start_boottime_ns == proof.start_boottime_ns
        }) {
            return Err(failure(
                "registration_conflict",
                "runtime already has a delegated carrier",
            ));
        }
        if self.reserved_instances as usize >= MAX_SESSION_INSTANCES {
            return Err(failure(
                "capacity_exceeded",
                "session instances including failed reservations",
            ));
        }
        let scopes: Vec<_> = proof
            .managed_directories
            .iter()
            .map(|path| target.view.session_scope(path).map_err(kernel_error))
            .collect::<Result<_, _>>()?;
        let identities =
            inspect_file_objects(&scopes.iter().collect::<Vec<_>>()).map_err(kernel_error)?;
        if self.retained_files + scopes.len() > 4096 {
            return Err(failure(
                "capacity_exceeded",
                "retained session scope objects",
            ));
        }
        let domain = match self
            .roots
            .iter()
            .position(|root| *root == (proof.cgroup_id, proof.hierarchy))
        {
            Some(index) => index as u32 + 1,
            None => {
                if self.roots.len() >= 8 {
                    return Err(failure("capacity_exceeded", "session cgroup roots"));
                }
                self.roots.len() as u32 + 1
            }
        };
        self.bound_registrations.insert(registration_id, key);
        self.reserved_instances += 1;
        let number = self.reserved_instances;
        let options = libbpf_sys::bpf_map_create_opts {
            sz: std::mem::size_of::<libbpf_sys::bpf_map_create_opts>() as _,
            map_flags: 1 << 10,
            ..Default::default()
        };
        let carrier = MapHandle::create(
            MapType::Array,
            Some("sight_session"),
            4,
            SESSION_CARRIER_STRIDE,
            SESSION_CARRIER_ROWS,
            &options,
        )
        .map_err(kernel_error)?;
        self.retained_files += scopes.len();
        self.staged_files.extend(scopes);
        for identity in identities {
            let mut scope = object_key(identity);
            scope.extend(domain.to_ne_bytes());
            scope.extend(0_u32.to_ne_bytes());
            self.map("private_scopes")?
                .update(&scope, &1_u32.to_ne_bytes(), MapFlags::ANY)
                .map_err(kernel_error)?;
        }
        self.map("carriers")?
            .update(
                &number.to_ne_bytes(),
                &carrier.as_fd().as_raw_fd().to_ne_bytes(),
                MapFlags::NO_EXIST,
            )
            .map_err(kernel_error)?;
        let mut instance_key = proof.start_boottime_ns.to_ne_bytes().to_vec();
        instance_key.extend(proof.kernel_pid.to_ne_bytes());
        instance_key.extend(0_u32.to_ne_bytes());
        let mut value = number.to_ne_bytes().to_vec();
        value.extend(domain.to_ne_bytes());
        value.extend(proof.pid_namespace_inode.to_ne_bytes());
        value.extend(proof.pid_namespace_level.to_ne_bytes());
        value.extend(0_u32.to_ne_bytes());
        self.map("instance_lifecycle")?
            .update(
                &number.to_ne_bytes(),
                &[1_u32.to_ne_bytes(), 0_u32.to_ne_bytes()].concat(),
                MapFlags::ANY,
            )
            .map_err(kernel_error)?;
        self.map("runtime_instances")?
            .update(&instance_key, &value, MapFlags::NO_EXIST)
            .map_err(kernel_error)?;
        if domain as usize > self.roots.len() {
            let mut root = proof.cgroup_id.get().to_ne_bytes().to_vec();
            root.extend(target.target.root_level.to_ne_bytes());
            root.extend(u32::from(proof.hierarchy == CgroupHierarchy::V2Unified).to_ne_bytes());
            self.map("session_roots")?
                .update(&(domain - 1).to_ne_bytes(), &root, MapFlags::ANY)
                .map_err(kernel_error)?;
            self.roots.push((proof.cgroup_id, proof.hierarchy));
        }
        let status = SessionInstanceStatus {
            registration_id,
            instance_key: key,
            coverage_ready: false,
            carrier_abi: SESSION_CARRIER_ABI,
        };
        self.instances.insert(
            registration_id,
            Instance {
                status: status.clone(),
                proof,
                number,
                carrier,
                held: Vec::new(),
                delegated: false,
            },
        );
        self.complete_registration(registration_id)
    }
}
