//! 可选内核链接保活；不把数字规则 pin 当成文件/cgroup对象引用持久化。

use libbpf_rs::{Link, MapFlags, MapHandle, ObjectBuilder, libbpf_sys};
use std::fs::{File, OpenOptions};
use std::os::fd::{AsFd, AsRawFd, FromRawFd};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;
use uuid::Uuid;

use super::{Binding, CgroupFileGuard, GuardError, HOOKS, MAP_ABI, RegisteredCgroup, bpf_error};

/// 从现有内核map读到的根与实际提交记录，不从恢复日志推断生效。
#[derive(Clone, Debug)]
pub struct KernelCgroupState {
    /// 根的完整内核身份。
    pub cgroup_id: u64,
    /// 实际完整层级。
    pub root_level: u32,
    /// v1memory或v2统一层级。
    pub hierarchy: agentsight_enforcement_protocol::CgroupHierarchy,
    /// 保留内核域，注册槽+1。
    pub domain: u32,
    /// 已激活代际，0表示未激活。
    pub generation: u32,
    /// 同一代际中的实际提交事务。
    pub transaction_id: Uuid,
}

impl CgroupFileGuard {
    /// 在部署侧已准备的私有 bpffs 空目录保活 maps/links。
    ///
    /// 调用者必须另行维持真实文件/容器对象引用；仅此方法不建立完整重启恢复保证。
    /// 不操作旧 Host pins，不在非空目录清场，失败保留已 pin 的对象供人工检查。
    pub fn pin_kernel(&mut self, directory: &Path) -> Result<(), GuardError> {
        let dir = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC)
            .open(directory)?;
        let metadata = dir.metadata()?;
        // SAFETY: 输出结构与借用目录FD有效，成功后完整初始化。
        let mut stat = std::mem::MaybeUninit::<libc::statfs>::uninit();
        if unsafe { libc::fstatfs(dir.as_raw_fd(), stat.as_mut_ptr()) } != 0 {
            return Err(std::io::Error::last_os_error().into());
        }
        let stat = unsafe { stat.assume_init() };
        if stat.f_type != 0xcafe4a11
            || metadata.uid() != unsafe { libc::geteuid() }
            || metadata.mode() & 0o077 != 0
            || std::fs::read_dir(directory)?.next().is_some()
        {
            return Err(GuardError::Identity(
                "private empty bpffs directory required",
            ));
        }
        for name in [
            "roots",
            "cg_active",
            "rules",
            "trees",
            "names",
            "errors",
            "audit_events",
            "audit_dropped",
        ] {
            let map = self
                .maps
                .get_mut(name)
                .ok_or_else(|| GuardError::Bpf(format!("missing {name}")))?;
            map.pin(directory.join(name)).map_err(bpf_error)?;
        }
        for (index, link) in self._links.iter_mut().enumerate() {
            link.pin(directory.join(format!("link-{index}")))
                .map_err(bpf_error)?;
        }
        self.kernel_pinned = Some(dir);
        Ok(())
    }

    /// 打开现有私有maps/links，验证目标BTF重定位后的程序tag及引用map，不重新attach或清場。
    pub fn open_existing(directory: &Path) -> Result<Self, GuardError> {
        let dir = private_directory(directory)?;
        let mut maps = std::collections::HashMap::new();
        let mut open = ObjectBuilder::default()
            .open_memory(include_bytes!(concat!(
                env!("OUT_DIR"),
                "/cgroup_file_guard.bpf.o"
            )))
            .map_err(bpf_error)?;
        for (name, key, value) in MAP_ABI {
            let map = MapHandle::from_pinned_path(directory.join(name)).map_err(bpf_error)?;
            if map.key_size() != key || map.value_size() != value {
                return Err(GuardError::Identity("pinned map ABI mismatch"));
            }
            open.map_mut(name)
                .ok_or(GuardError::Identity("embedded map missing"))?
                .reuse_fd(map.as_fd())
                .map_err(bpf_error)?;
            maps.insert(name.to_string(), map);
        }
        // 只加载未挂接的对照程序并比较，避免把未知pinned程序当正确保护。
        let expected = open.load().map_err(bpf_error)?;
        let mut links = Vec::new();
        for (index, name) in HOOKS.iter().enumerate() {
            let link = Link::open(directory.join(format!("link-{index}"))).map_err(bpf_error)?;
            let program = expected
                .prog(name)
                .ok_or(GuardError::Identity("embedded hook missing"))?;
            verify_link(&link, program.as_fd().as_raw_fd())?;
            links.push(link);
        }
        drop(expected);
        let audit = super::AuditCollector::new(
            maps.get("audit_events")
                .ok_or(GuardError::Identity("audit ring missing"))?,
        )?;
        let mut guard = Self {
            maps,
            _links: links,
            bindings: std::collections::HashMap::new(),
            used_roots: 0,
            used_rules: 0,
            kernel_pinned: Some(dir),
            audit,
        };
        for state in guard.kernel_states()? {
            guard.used_roots = guard.used_roots.max(state.domain as usize);
        }
        guard.used_rules = guard.map("rules")?.keys().count()
            + guard.map("trees")?.keys().count()
            + guard.map("names")?.keys().count();
        Ok(guard)
    }

    /// 从内核map核对提交记录，未激活根也保留槽，不能因重启就复用旧域。
    pub fn kernel_states(&self) -> Result<Vec<KernelCgroupState>, GuardError> {
        let mut result = Vec::new();
        for slot in 0..8_u32 {
            let value = self
                .map("roots")?
                .lookup(&slot.to_ne_bytes(), MapFlags::ANY)
                .map_err(bpf_error)?
                .ok_or(GuardError::Identity("root slot absent"))?;
            if value.len() != 16 {
                return Err(GuardError::Identity("root slot ABI mismatch"));
            }
            let id = word64(&value[0..8]);
            if id == 0 {
                continue;
            }
            let level = word32(&value[8..12]);
            if level == 0 || level >= 4096 {
                return Err(GuardError::Identity("pinned root level invalid"));
            }
            let hierarchy = match word32(&value[12..16]) {
                0 => agentsight_enforcement_protocol::CgroupHierarchy::V1Memory,
                1 => agentsight_enforcement_protocol::CgroupHierarchy::V2Unified,
                _ => return Err(GuardError::Identity("pinned hierarchy invalid")),
            };
            let active = self
                .map("cg_active")?
                .lookup(&id.to_ne_bytes(), MapFlags::ANY)
                .map_err(bpf_error)?;
            let (generation, transaction_id) = if let Some(active) = active {
                if active.len() != 48
                    || word32(&active[0..4]) != slot + 1
                    || word32(&active[4..8]) == 0
                {
                    return Err(GuardError::Identity("invalid pinned generation"));
                }
                let transaction = Uuid::from_slice(&active[32..48])
                    .map_err(|_| GuardError::Identity("pinned transaction invalid"))?;
                if transaction.is_nil() {
                    return Err(GuardError::Identity("pinned transaction is nil"));
                }
                (word32(&active[4..8]), transaction)
            } else {
                (0, Uuid::nil())
            };
            result.push(KernelCgroupState {
                cgroup_id: id,
                root_level: level,
                hierarchy,
                domain: slot + 1,
                generation,
                transaction_id,
            });
        }
        Ok(result)
    }

    /// 恢复真实对象后核验实际激活事务，只重建用户态引用，不修改现有内核策略。
    pub fn restore_active(
        &mut self,
        registration: RegisteredCgroup,
        generation: u32,
        transaction: Uuid,
        files: Vec<File>,
    ) -> Result<(), GuardError> {
        registration.check_live()?;
        let target = registration.target();
        if self.bindings.contains_key(&target.registration_id) {
            return Err(GuardError::Overlap);
        }
        let state = self
            .kernel_states()?
            .into_iter()
            .find(|state| {
                state.cgroup_id == target.cgroup_id.get() && state.hierarchy == target.hierarchy
            })
            .ok_or(GuardError::Identity("restored root missing"))?;
        if state.root_level != target.root_level
            || state.generation != generation
            || state.transaction_id != transaction
            || generation == 0
        {
            return Err(GuardError::Identity(
                "restored state does not match pinned transaction",
            ));
        }
        if self
            .bindings
            .values()
            .map(|binding| binding.held_files.len())
            .sum::<usize>()
            + files.len()
            > super::MAX_CGROUP_RULES
        {
            return Err(GuardError::Capacity("restored file references"));
        }
        // 元数据和事务一致不足以恢复对象；逐项核验所有保留代际的实际FD分配身份。
        let identities = super::inspect_file_objects(&files.iter().collect::<Vec<_>>())?;
        let held: std::collections::HashSet<_> = identities
            .iter()
            .map(|identity| {
                let mut key = identity.inode.to_ne_bytes().to_vec();
                key.extend(identity.device.to_ne_bytes());
                key.extend(identity.allocation_generation.to_ne_bytes());
                key
            })
            .collect();
        let mut matched = 0;
        for name in ["rules", "trees", "names"] {
            for key in self.map(name)?.keys() {
                if key.len() != if name == "names" { 288 } else { 24 } {
                    return Err(GuardError::Identity("restored rule key ABI mismatch"));
                }
                if key[12..16] != state.domain.to_ne_bytes() {
                    continue;
                }
                let mut identity = key[0..12].to_vec();
                identity.extend(&key[20..24]);
                if !held.contains(&identity) {
                    return Err(GuardError::Identity(
                        "restored file references are incomplete or stale",
                    ));
                }
                matched += 1;
                if matched > super::MAX_CGROUP_RULES {
                    return Err(GuardError::Capacity("restored rule inspection"));
                }
            }
        }
        if matched == 0 {
            return Err(GuardError::Identity(
                "active restored policy has no retained rules",
            ));
        }
        self.bindings.insert(
            target.registration_id,
            Binding {
                registration,
                domain: state.domain,
                generation,
                transaction_id: transaction,
                held_files: files,
                active: true,
            },
        );
        Ok(())
    }

    /// 查询时再次核对真实根存活和内核激活代际，不能沿用缓存的enforced状态。
    pub fn verify_active(&self, registration_id: Uuid, generation: u32) -> Result<(), GuardError> {
        let binding = self
            .bindings
            .get(&registration_id)
            .ok_or(GuardError::NotFound)?;
        binding.registration.check_live()?;
        let value = self
            .map("cg_active")?
            .lookup(
                &binding.registration.target.cgroup_id.get().to_ne_bytes(),
                MapFlags::ANY,
            )
            .map_err(bpf_error)?
            .ok_or(GuardError::Identity("active kernel record missing"))?;
        if value.len() != 48
            || word32(&value[0..4]) != binding.domain
            || word32(&value[4..8]) != generation
            || value[32..48] != *binding.transaction_id.as_bytes()
            || !binding.active
        {
            return Err(GuardError::Identity(
                "active kernel record differs from binding",
            ));
        }
        Ok(())
    }

    /// 仅报告当前实例 maps/links 已保活；对象持有者/元数据恢复仍需独立核验。
    pub fn kernel_pinned(&self) -> bool {
        self.kernel_pinned.is_some()
    }

    /// 复制内核身份及所有历史文件的真实引用，交由受信同内核持有者托管。
    ///
    /// 收到这份引用不意味着安全回收完成；持有者须与执行面独立生命周期管理。
    pub fn retained_objects(&self) -> Result<Vec<File>, GuardError> {
        let mut objects = Vec::new();
        for binding in self.bindings.values() {
            let directory =
                binding
                    .registration
                    .directory()
                    .ok_or(GuardError::ObservationUnavailable(
                        "mountless registrations cannot be exported as retained directory objects",
                    ))?;
            objects.push(directory.try_clone()?);
            for file in &binding.held_files {
                objects.push(file.try_clone()?);
            }
        }
        Ok(objects)
    }
}

fn private_directory(path: &Path) -> Result<File, GuardError> {
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(path)?;
    let metadata = file.metadata()?;
    let mut stat = std::mem::MaybeUninit::<libc::statfs>::uninit();
    // SAFETY: 借用目录FD及完整输出空间有效。
    if unsafe { libc::fstatfs(file.as_raw_fd(), stat.as_mut_ptr()) } != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    if unsafe { stat.assume_init() }.f_type != 0xcafe4a11
        || metadata.uid() != unsafe { libc::geteuid() }
        || metadata.mode() & 0o077 != 0
    {
        return Err(GuardError::Identity(
            "private owned bpffs directory required",
        ));
    }
    Ok(file)
}

fn verify_link(link: &Link, expected: i32) -> Result<(), GuardError> {
    let mut info = libbpf_sys::bpf_link_info::default();
    let mut size = std::mem::size_of_val(&info) as u32;
    // SAFETY: 有效linkFD与完整输出结构。
    if unsafe {
        libbpf_sys::bpf_obj_get_info_by_fd(
            link.as_fd().as_raw_fd(),
            (&mut info as *mut libbpf_sys::bpf_link_info).cast(),
            &mut size,
        )
    } != 0
    {
        return Err(std::io::Error::last_os_error().into());
    }
    let fd = unsafe { libbpf_sys::bpf_prog_get_fd_by_id(info.prog_id) };
    if fd < 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    let actual = unsafe { File::from_raw_fd(fd) };
    let (actual, actual_maps) = program_info(actual.as_raw_fd())?;
    let (expected, expected_maps) = program_info(expected)?;
    if actual.tag != expected.tag
        || actual.type_ != expected.type_
        || actual.attach_btf_id != expected.attach_btf_id
        || actual_maps != expected_maps
    {
        return Err(GuardError::Identity(
            "pinned program or referenced maps do not match embedded program",
        ));
    }
    Ok(())
}

fn program_info(fd: i32) -> Result<(libbpf_sys::bpf_prog_info, Vec<u32>), GuardError> {
    let mut info = libbpf_sys::bpf_prog_info::default();
    let mut size = std::mem::size_of_val(&info) as u32;
    if unsafe {
        libbpf_sys::bpf_obj_get_info_by_fd(
            fd,
            (&mut info as *mut libbpf_sys::bpf_prog_info).cast(),
            &mut size,
        )
    } != 0
    {
        return Err(std::io::Error::last_os_error().into());
    }
    if info.nr_map_ids > 64 {
        return Err(GuardError::Identity(
            "program map count exceeds expected capacity",
        ));
    }
    let mut maps = vec![0; info.nr_map_ids as usize];
    // 首次查询会填写指令等长度；不能连同空指针回传，否则5.10试图复制到NULL。
    info = libbpf_sys::bpf_prog_info {
        nr_map_ids: info.nr_map_ids,
        map_ids: maps.as_mut_ptr() as u64,
        ..Default::default()
    };
    if unsafe {
        libbpf_sys::bpf_obj_get_info_by_fd(
            fd,
            (&mut info as *mut libbpf_sys::bpf_prog_info).cast(),
            &mut size,
        )
    } != 0
    {
        return Err(std::io::Error::last_os_error().into());
    }
    maps.sort_unstable();
    Ok((info, maps))
}
fn word32(value: &[u8]) -> u32 {
    let mut bytes = [0; 4];
    bytes.copy_from_slice(value);
    u32::from_ne_bytes(bytes)
}
fn word64(value: &[u8]) -> u64 {
    let mut bytes = [0; 8];
    bytes.copy_from_slice(value);
    u64::from_ne_bytes(bytes)
}
