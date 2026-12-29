//! 候选会话内核后端：可信实例对象库、专属载体、固定期限与 fork 继承。

use crate::cgroup_file_guard::{FileObjectIdentity, RegisteredFileView, inspect_file_objects};
use crate::session_control::{SessionKernel, failure};
use agentsight_enforcement_protocol::*;
use libbpf_rs::{Link, MapFlags, MapHandle, MapType, ObjectBuilder, libbpf_sys};
use std::collections::{BTreeMap, HashMap};
use std::fs::File;
use std::os::fd::{AsFd, BorrowedFd};
use std::path::Path;
use uuid::Uuid;

mod audit;
mod aw;
mod bootstrap;
mod carrier;
mod identity;
mod proof;
mod registration;
use audit::SessionAuditCollector;
pub use identity::inspect_instance;
pub use proof::SessionInstanceProof;

struct Target {
    target: CgroupTarget,
    view: RegisteredFileView,
}
struct Instance {
    status: SessionInstanceStatus,
    proof: SessionInstanceProof,
    number: u32,
    carrier: MapHandle,
    // 身份键中的真实对象必须保留；关闭控制连接不能释放保护对象。
    held: Vec<File>,
    delegated: bool,
}

/// 与原 cgroup 程序分离，默认 feature 不创建该执行面或改变旧 pinned ABI。
pub struct NativeSessionKernel {
    maps: HashMap<String, MapHandle>,
    _links: Vec<Link>,
    targets: HashMap<Uuid, Target>,
    proofs: HashMap<Uuid, SessionInstanceProof>,
    instances: HashMap<Uuid, Instance>,
    // 已开始登记的容器不允许换成另一 Runtime，即使 FD 交付失败。
    bound_registrations: HashMap<Uuid, Uuid>,
    roots: Vec<(CgroupId, CgroupHierarchy)>,
    retained_rules: usize,
    retained_files: usize,
    reserved_instances: u32,
    // 准备失败的对象仍可能已进入范围 Map，保留引用并计入预算，不复用身份。
    staged_files: Vec<File>,
    audit: SessionAuditCollector,
    bootstrap: Option<crate::cgroup_object_channel::CgroupObjectChannel>,
    listener: Option<carrier::Listener>,
    aw: Option<aw::Service>,
    new_registration: Option<SessionInstanceStatus>,
}
impl NativeSessionKernel {
    /// 只加载候选模块；全部必要文件/任务 hooks 成功后返回。
    pub fn load(proofs: Vec<SessionInstanceProof>) -> Result<Self, RemoteError> {
        Self::load_guard(proofs, false)
    }

    fn load_guard(proofs: Vec<SessionInstanceProof>, direct: bool) -> Result<Self, RemoteError> {
        if std::env::consts::ARCH != "x86_64" {
            return Err(failure(
                "unsupported_environment",
                "candidate carrier memory ordering is verified only on x86_64",
            ));
        }
        if proofs.len() > MAX_SESSION_INSTANCES {
            return Err(failure("capacity_exceeded", "session instance proofs"));
        }
        if direct {
            crate::cgroup_file_guard::verify_observed_lsm().map_err(kernel_error)?;
        } else {
            let active =
                std::fs::read_to_string("/sys/kernel/security/lsm").map_err(kernel_error)?;
            if !active.trim().split(',').any(|value| value == "bpf") {
                return Err(failure("unsupported_environment", "BPF-LSM inactive"));
            }
        }
        let mut source: HashMap<Uuid, SessionInstanceProof> = HashMap::new();
        for proof in proofs {
            proof.validate()?;
            let mut incoming = proof.managed_directories.clone();
            incoming.sort();
            for old in source
                .values()
                .filter(|old| old.cgroup_id == proof.cgroup_id && old.hierarchy == proof.hierarchy)
            {
                let mut previous = old.managed_directories.clone();
                previous.sort();
                if incoming != previous {
                    return Err(failure(
                        "scope_overlap",
                        "inconsistent managed directories of the same root",
                    ));
                }
            }
            if source.insert(proof.instance_key, proof).is_some() {
                return Err(failure(
                    "registration_conflict",
                    "duplicate session instance key",
                ));
            }
        }
        let mut open = ObjectBuilder::default()
            .open_memory(include_bytes!(concat!(
                env!("OUT_DIR"),
                "/cgroup_session_guard.bpf.o"
            )))
            .map_err(kernel_error)?;
        open.prog_mut("session_peer")
            .ok_or_else(|| failure("internal_error", "carrier peer hook missing"))?
            .set_autoload(direct)
            .map_err(kernel_error)?;
        let mut object = open.load().map_err(kernel_error)?;
        let mut maps = HashMap::new();
        for (name, key, value) in [
            ("carriers", 4, 4),
            ("carrier_peer", 4, carrier::QUERY_SIZE as u32),
            ("session_roots", 4, 16),
            ("runtime_instances", 16, 24),
            ("observed_instances", 4, 8),
            ("instance_lifecycle", 4, 8),
            ("default_access", 4, 4),
            ("inherited_sessions", 16, 48),
            ("pending_exec", 8, 48),
            ("session_active", 40, 48),
            ("private_scopes", 24, 4),
            ("session_denies", 64, 24),
            ("session_names", 328, 8),
            ("session_errors", 4, 8),
            ("session_events", 0, 0),
        ] {
            let map = object
                .map(name)
                .ok_or_else(|| failure("unsupported_environment", format!("missing {name}")))?;
            if map.key_size() != key || map.value_size() != value {
                return Err(failure(
                    "unsupported_environment",
                    format!("session map ABI mismatch: {name}"),
                ));
            }
            if name == "session_active" {
                // Both invalidation and activation rely on atomic hash replacement.
                // In-place BPF writes would invalidate the single-lookup snapshot.
                let flags = libbpf_sys::BPF_F_NO_PREALLOC | libbpf_sys::BPF_F_RDONLY_PROG;
                if map.map_type() != MapType::Hash
                    || map.info().map_err(kernel_error)?.info.map_flags & flags != flags
                {
                    return Err(failure(
                        "unsupported_environment",
                        "session_active requires a non-preallocated, program-read-only hash",
                    ));
                }
            }
            maps.insert(
                name.to_owned(),
                MapHandle::try_clone(map).map_err(kernel_error)?,
            );
        }
        let audit = SessionAuditCollector::new(
            maps.get("session_events")
                .ok_or_else(|| failure("internal_error", "audit map missing"))?,
        )?;
        let mut links = Vec::new();
        if direct {
            links.push(
                object
                    .prog_mut("session_peer")
                    .ok_or_else(|| failure("internal_error", "carrier peer hook missing"))?
                    .attach_lsm()
                    .map_err(kernel_error)?,
            );
        }
        for name in [
            "session_open",
            "session_permission",
            "session_unlink",
            "session_rmdir",
            "session_truncate",
            "session_setattr",
            "session_create",
            "session_mkdir",
            "session_rename",
            "session_link",
            "session_symlink",
            "session_mmap",
            "session_mprotect",
            "session_ioctl",
            "session_exec_prepare",
        ] {
            links.push(
                object
                    .prog_mut(name)
                    .ok_or_else(|| failure("internal_error", "session hook missing"))?
                    .attach_lsm()
                    .map_err(kernel_error)?,
            );
        }
        for (name, event) in [
            ("session_fork", "sched_process_fork"),
            ("session_exit", "sched_process_exit"),
            ("session_exec", "sched_process_exec"),
        ] {
            links.push(
                object
                    .prog_mut(name)
                    .ok_or_else(|| failure("internal_error", "session task hook missing"))?
                    .attach_raw_tracepoint(event)
                    .map_err(kernel_error)?,
            );
        }
        drop(object);
        Ok(Self {
            maps,
            _links: links,
            targets: HashMap::new(),
            proofs: source,
            instances: HashMap::new(),
            bound_registrations: HashMap::new(),
            roots: Vec::new(),
            retained_rules: 0,
            retained_files: 0,
            reserved_instances: 0,
            staged_files: Vec::new(),
            audit,
            bootstrap: None,
            listener: None,
            aw: None,
            new_registration: None,
        })
    }
    /// 受信启动器补充实例证明，不能替换已配置对象或改变同一根的受管范围。
    pub fn configure_instance(&mut self, proof: SessionInstanceProof) -> Result<(), RemoteError> {
        proof.validate()?;
        if let Some(old) = self.proofs.get(&proof.instance_key) {
            return if old == &proof {
                Ok(())
            } else {
                Err(failure(
                    "registration_conflict",
                    "trusted session proof changed",
                ))
            };
        }
        if self.proofs.len() >= MAX_SESSION_INSTANCES {
            return Err(failure("capacity_exceeded", "session instance proofs"));
        }
        let mut incoming = proof.managed_directories.clone();
        incoming.sort();
        for old in self
            .proofs
            .values()
            .filter(|old| old.cgroup_id == proof.cgroup_id && old.hierarchy == proof.hierarchy)
        {
            let mut previous = old.managed_directories.clone();
            previous.sort();
            if incoming != previous {
                return Err(failure(
                    "scope_overlap",
                    "all instances of a root must share fixed managed directories",
                ));
            }
        }
        self.proofs.insert(proof.instance_key, proof);
        Ok(())
    }
    fn map(&self, name: &str) -> Result<&MapHandle, RemoteError> {
        self.maps
            .get(name)
            .ok_or_else(|| failure("internal_error", format!("missing session map {name}")))
    }
    /// 可信启动器借用已登记实例的专属载体，不暴露其他 Map 或 FD 数字控制操作。
    pub fn carrier_fd(&self, registration_id: Uuid) -> Result<BorrowedFd<'_>, RemoteError> {
        Ok(self
            .instances
            .get(&registration_id)
            .ok_or_else(|| failure("not_found", "unknown session instance"))?
            .carrier
            .as_fd())
    }
    /// Enable the carrier only after verifying the handoff and matching the offered Map ID.
    pub fn confirm_delegation(
        &mut self,
        registration_id: Uuid,
        map_id: u32,
    ) -> Result<(), RemoteError> {
        let instance = self
            .instances
            .get_mut(&registration_id)
            .ok_or_else(|| failure("not_found", "unknown session instance"))?;
        if instance.carrier.info().map_err(kernel_error)?.info.id != map_id {
            return Err(failure(
                "registration_conflict",
                "delegated carrier object mismatch",
            ));
        }
        if !instance.delegated {
            self.maps
                .get("default_access")
                .ok_or_else(|| failure("internal_error", "default access map absent"))?
                .update(
                    &instance.number.to_ne_bytes(),
                    &1_u32.to_ne_bytes(),
                    MapFlags::ANY,
                )
                .map_err(kernel_error)?;
            instance.delegated = true;
        }
        Ok(())
    }
    /// 向受信对象通道发送载体附件；普通控制 STREAM 不附带 FD。
    pub fn delegate(
        &self,
        registration_id: Uuid,
        channel: &crate::cgroup_object_channel::CgroupObjectChannel,
    ) -> Result<(), RemoteError> {
        let instance = self
            .instances
            .get(&registration_id)
            .ok_or_else(|| failure("not_found", "unknown session instance"))?;
        let data = serde_json::to_vec(&(
            SESSION_CARRIER_ABI,
            SESSION_CARRIER_ROWS,
            SESSION_CARRIER_STRIDE,
            &instance.status,
        ))
        .map_err(kernel_error)?;
        channel
            .send_packet(&data, &[instance.carrier.as_fd()])
            .map_err(kernel_error)
    }
    /// 有界真实拒绝事件；未包含所有允许操作或永久存档。
    pub fn audit_events(&self) -> Result<Vec<SessionKernelAudit>, RemoteError> {
        self.audit.take()
    }
    /// 身份/继承/审计容量失败计数，非零时不能声称完整执行链路健康。
    pub fn error_count(&self) -> Result<u64, RemoteError> {
        let data = self
            .map("session_errors")?
            .lookup(&0_u32.to_ne_bytes(), MapFlags::ANY)
            .map_err(kernel_error)?
            .ok_or_else(|| failure("internal_error", "session error counter absent"))?;
        word64(&data)
    }
    fn lifecycle(&self, id: Uuid) -> Option<u32> {
        let instance = self.instances.get(&id)?;
        let raw = self
            .map("instance_lifecycle")
            .ok()?
            .lookup(&instance.number.to_ne_bytes(), MapFlags::ANY)
            .ok()??;
        let state = u32::from_ne_bytes(raw.get(..4)?.try_into().ok()?);
        let uncertain = u32::from_ne_bytes(raw.get(4..8)?.try_into().ok()?);
        match (state, uncertain) {
            (2, _) => Some(2),
            (1, 0) => Some(1),
            _ => None,
        }
    }

    fn key(&self, request: &SessionPolicyRequest) -> Result<Vec<u8>, RemoteError> {
        let instance = self
            .instances
            .get(&request.registration_id)
            .ok_or_else(|| failure("not_found", "unknown session instance"))?;
        let mut key = request.session_key.digest().map_err(kernel_error)?.to_vec();
        key.extend(instance.number.to_ne_bytes());
        key.extend(0_u32.to_ne_bytes());
        Ok(key)
    }
}
impl SessionKernel for NativeSessionKernel {
    fn take_registration(&mut self) -> Option<SessionInstanceStatus> {
        self.new_registration.take()
    }

    fn poll_carrier(
        &mut self,
        live: &dyn Fn(Uuid) -> bool,
        parent: &mut crate::session_control::SessionParent<'_>,
    ) {
        if let Some(mut listener) = self.listener.take() {
            listener.poll(self, live, parent);
            self.listener = Some(listener);
        }
    }

    fn take_audit(&mut self) -> Result<Vec<SessionAuditEvent>, RemoteError> {
        let mut events = Vec::new();
        for raw in self.audit.take()? {
            let instance = self
                .instances
                .values()
                .find(|instance| instance.number == raw.instance);
            events.push(SessionAuditEvent {
                sequence: 0,
                registration_id: instance.map(|value| value.status.registration_id),
                authorization_id: None,
                session_key: None,
                identity_digest: raw.identity_digest,
                security_version: raw.security_version,
                timestamp_ns: raw.timestamp_ns.to_string(),
                kernel_pid: (raw.pid_tgid >> 32) as u32,
                kernel_tid: raw.pid_tgid as u32,
                operation: raw.operation,
                reason: raw.reason,
                source: raw.source,
            });
        }
        Ok(events)
    }
    fn audit_error_count(&self) -> Result<u64, RemoteError> {
        self.error_count()
    }
    fn provide_target(&mut self, target: CgroupTarget, view: File) -> Result<(), RemoteError> {
        if let Some(existing) = self.targets.get(&target.registration_id) {
            if existing.target != target {
                return Err(failure(
                    "registration_conflict",
                    "session parent target changed",
                ));
            }
            return Ok(());
        }
        if self.targets.len() >= 8 {
            return Err(failure("capacity_exceeded", "session parent target limit"));
        }
        let directory =
            RegisteredFileView::new(view, target.file_view_generation).map_err(kernel_error)?;
        self.targets.insert(
            target.registration_id,
            Target {
                target,
                view: directory,
            },
        );
        Ok(())
    }
    fn capabilities(&self) -> SessionCapabilities {
        SessionCapabilities {
            carrier_abi: SESSION_CARRIER_ABI,
            file_syscalls: true,
            shell_inheritance: true,
            gaps: vec![
                "candidate_abi_not_product_integration".into(),
                "whole_sidecar_recovery_unavailable".into(),
                "existing_memory_mappings_outside_scope".into(),
                "asynchronous_io_outside_scope".into(),
            ],
        }
    }
    fn register(
        &mut self,
        registration_id: Uuid,
        key: Uuid,
    ) -> Result<SessionInstanceStatus, RemoteError> {
        self.register_instance(registration_id, key)
    }
    fn instance_destroyed(&self, id: Uuid) -> bool {
        self.lifecycle(id) == Some(2)
    }
    fn instance_ready(&self, id: Uuid) -> bool {
        if self.error_count() != Ok(0) || self.lifecycle(id) != Some(1) {
            return false;
        }
        let Some(instance) = self.instances.get(&id) else {
            return false;
        };
        if !instance.delegated {
            return false;
        }
        self.map("observed_instances")
            .and_then(|map| {
                map.lookup(&instance.number.to_ne_bytes(), MapFlags::ANY)
                    .map_err(kernel_error)
            })
            .ok()
            .flatten()
            .and_then(|bytes| word64(&bytes).ok())
            == Some(instance.proof.start_boottime_ns)
    }
    fn disable_default_access(&self, registration_id: Uuid) -> Result<(), RemoteError> {
        let instance = self
            .instances
            .get(&registration_id)
            .ok_or_else(|| failure("not_found", "unknown session instance"))?;
        self.map("default_access")?
            .update(
                &instance.number.to_ne_bytes(),
                &0_u32.to_ne_bytes(),
                MapFlags::ANY,
            )
            .map_err(kernel_error)
    }
    fn invalidate(&mut self, request: &SessionPolicyRequest) -> Result<(), RemoteError> {
        let key = self.key(request)?;
        let mut value = request.security_version.to_ne_bytes().to_vec();
        value.extend(0_u64.to_ne_bytes());
        value.resize(48, 0);
        self.map("session_active")?
            .update(&key, &value, MapFlags::ANY)
            .map_err(kernel_error)
    }
    fn install(
        &mut self,
        request: &SessionPolicyRequest,
        deadline: Option<u64>,
    ) -> Result<(), RemoteError> {
        let registration_id = request.registration_id;
        let instance = self
            .instances
            .get(&registration_id)
            .ok_or_else(|| failure("not_found", "unknown instance"))?;
        let target = self
            .targets
            .get(&instance.status.registration_id)
            .ok_or_else(|| failure("not_found", "unknown parent"))?;
        let mut files = Vec::new();
        let auth = self.key(request)?;
        let mut prefix = auth.clone();
        prefix.extend(request.security_version.to_ne_bytes());
        let mut masks = [0_u64; 3];
        let mut denied = BTreeMap::<Vec<u8>, (u64, u64, u32)>::new();
        let mut names = BTreeMap::<Vec<u8>, u64>::new();
        if let Some(policy) = &request.file_protection_policy
            && !policy.targets.is_empty()
        {
            for path in policy.targets.iter().flat_map(|target| {
                std::iter::once(&target.path).chain(target.exclusions.iter().map(|item| &item.path))
            }) {
                if !instance
                    .proof
                    .managed_directories
                    .iter()
                    .any(|root| Path::new(path).starts_with(root))
                {
                    return Err(failure(
                        "unsupported_policy",
                        "restriction outside declared managed directories",
                    ));
                }
            }
            let resolved = target
                .view
                .resolve_policy(
                    policy,
                    request.coverage_mode,
                    Some(4096_usize.saturating_sub(self.retained_files + files.len())),
                )
                .map_err(kernel_error)?;
            let refs = resolved
                .entries
                .iter()
                .map(|rule| &rule.file)
                .chain(resolved.boundaries.iter().map(|rule| &rule.file))
                .chain(resolved.names.iter().map(|rule| &rule.parent))
                .collect::<Vec<_>>();
            if self.retained_files + files.len() + refs.len() + resolved.held.len() > 4096 {
                return Err(failure(
                    "capacity_exceeded",
                    "retained session restriction objects",
                ));
            }
            let mut objects = inspect_file_objects(&refs)
                .map_err(kernel_error)?
                .into_iter();
            let exact_count = resolved.entries.len();
            for (rule, object) in resolved
                .entries
                .into_iter()
                .zip(objects.by_ref().take(exact_count))
            {
                denied
                    .entry([prefix.clone(), object_key(object)].concat())
                    .or_default()
                    .2 |= rule.mask;
                files.push(rule.file);
            }
            let boundary_count = resolved.boundaries.len();
            for (rule, object) in resolved
                .boundaries
                .into_iter()
                .zip(objects.by_ref().take(boundary_count))
            {
                let bit = 1_u64 << rule.target;
                if rule.exclusion || rule.mask & 7 != 0 {
                    let entry = denied
                        .entry([prefix.clone(), object_key(object)].concat())
                        .or_default();
                    if rule.exclusion {
                        entry.1 |= bit;
                    } else {
                        entry.0 |= bit;
                        for (index, mask) in masks.iter_mut().enumerate() {
                            if rule.mask & (1 << index) != 0 {
                                *mask |= bit;
                            }
                        }
                    }
                }
                files.push(rule.file);
            }
            for (rule, object) in resolved.names.into_iter().zip(objects) {
                let mut key = [prefix.clone(), object_key(object)].concat();
                key.extend((rule.name.len() as u32).to_ne_bytes());
                key.extend(rule.name);
                key.resize(328, 0);
                *names.entry(key).or_default() |= 1_u64 << rule.target;
                files.push(rule.parent);
            }
            files.extend(resolved.held);
        }
        let restricted = !denied.is_empty() || !names.is_empty();
        if self.retained_rules + denied.len() + names.len() > 4096
            || self.retained_files + files.len() > 4096
        {
            return Err(failure(
                "capacity_exceeded",
                "retained session rules or objects",
            ));
        }
        let instance = self
            .instances
            .get_mut(&registration_id)
            .ok_or_else(|| failure("not_found", "unknown instance"))?;
        self.retained_files += files.len();
        // 先保留真实引用；写入部分规则后失败也不能释放其对象。
        instance.held.extend(files);
        for (key, (includes, excludes, exact)) in denied {
            let mut value = includes.to_ne_bytes().to_vec();
            value.extend(excludes.to_ne_bytes());
            value.extend(exact.to_ne_bytes());
            value.extend(0_u32.to_ne_bytes());
            self.map("session_denies")?
                .update(&key, &value, MapFlags::ANY)
                .map_err(kernel_error)?;
            self.retained_rules += 1;
        }
        for (key, bits) in names {
            self.map("session_names")?
                .update(&key, &bits.to_ne_bytes(), MapFlags::ANY)
                .map_err(kernel_error)?;
            self.retained_rules += 1;
        }
        let mut value = request.security_version.to_ne_bytes().to_vec();
        value.extend(deadline.unwrap_or_default().to_ne_bytes());
        value.extend(1_u32.to_ne_bytes());
        value.extend(u32::from(restricted).to_ne_bytes());
        for mask in masks {
            value.extend(mask.to_ne_bytes());
        }
        self.map("session_active")?
            .update(&auth, &value, MapFlags::ANY)
            .map_err(kernel_error)
    }
    fn monotonic_ns(&self) -> Result<u64, RemoteError> {
        clock(libc::CLOCK_BOOTTIME)
    }
    fn deadline_ns(&self, until: u64) -> Result<u64, RemoteError> {
        let before = clock(libc::CLOCK_BOOTTIME)?;
        let wall = clock(libc::CLOCK_REALTIME)?;
        let after = clock(libc::CLOCK_BOOTTIME)?;
        let until = until
            .checked_mul(1_000_000)
            .ok_or_else(|| failure("invalid_request", "deadline overflow"))?;
        if after.saturating_sub(before) > 50_000_000 || until <= wall {
            return Err(failure(
                "invalid_request",
                "expired authorization or unstable clock sample",
            ));
        }
        before
            .checked_add(
                until
                    .checked_sub(wall)
                    .ok_or_else(|| failure("invalid_request", "deadline overflow"))?,
            )
            .ok_or_else(|| failure("invalid_request", "deadline overflow"))
    }
}
fn object_key(identity: FileObjectIdentity) -> Vec<u8> {
    let mut data = identity.inode.to_ne_bytes().to_vec();
    data.extend(identity.device.to_ne_bytes());
    data.extend(identity.allocation_generation.to_ne_bytes());
    data
}
fn word64(data: &[u8]) -> Result<u64, RemoteError> {
    Ok(u64::from_ne_bytes(data.try_into().map_err(|_| {
        failure("internal_error", "session map value ABI mismatch")
    })?))
}
fn clock(kind: libc::clockid_t) -> Result<u64, RemoteError> {
    let mut value = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    // SAFETY: 完整 timespec 输出和固定合法时钟，失败不使用输出。
    if unsafe { libc::clock_gettime(kind, &mut value) } != 0 {
        return Err(kernel_error(std::io::Error::last_os_error()));
    }
    let seconds = u64::try_from(value.tv_sec).map_err(kernel_error)?;
    let nanos = u64::try_from(value.tv_nsec).map_err(kernel_error)?;
    seconds
        .checked_mul(1_000_000_000)
        .and_then(|value| value.checked_add(nanos))
        .ok_or_else(|| failure("internal_error", "clock overflow"))
}
fn kernel_error(error: impl std::fmt::Display) -> RemoteError {
    failure("unsupported_environment", error.to_string())
}

pub use audit::SessionKernelAudit;
