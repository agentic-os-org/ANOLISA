//! cgroup v1/v2 文件执行组件：真实根登记、同挂载目录边界和原子代际提交。
//!
//! 原生UDS接线仍对完整预检/恢复缺失保持失败；不能据组件提交承诺完整生产防护。

use std::collections::{BTreeMap, HashMap};
use std::fs::File;
use std::os::unix::fs::MetadataExt;

use agentsight_enforcement_protocol::{CgroupValidationError, FileProtections};
use libbpf_rs::{Link, MapFlags, MapHandle, ObjectBuilder};
use thiserror::Error;
use uuid::Uuid;

mod file_identity;
mod identity;
pub use file_identity::{FileObjectIdentity, inspect_file_objects};
mod kernel_identity;
mod lifetime;
pub use lifetime::KernelCgroupState;
mod provider;
pub use identity::{RegisteredCgroup, current_boot_id};
pub use provider::{RegisteredFileView, ResolvedFilePolicy, open_directory};

/// 单个内核实例中支持的互不重叠目标数量；注册槽在卸载前不复用。
pub const MAX_CGROUP_ROOTS: usize = 8;
/// 包含未回收旧代际的最大精确文件规则数；满载时拒绝更新并保留旧策略。
pub const MAX_CGROUP_RULES: usize = 4096;
pub(super) const MAP_ABI: [(&str, u32, u32); 6] = [
    ("roots", 4, 16),
    ("cg_active", 8, 48),
    ("rules", 24, 4),
    ("trees", 24, 24),
    ("names", 288, 8),
    ("errors", 4, 8),
];
pub(super) const HOOKS: [&str; 11] = [
    "cg_open",
    "cg_permission",
    "cg_ioctl",
    "cg_unlink",
    "cg_rmdir",
    "cg_truncate",
    "cg_rename",
    "cg_link",
    "cg_symlink",
    "cg_mmap",
    "cg_mprotect",
];

/// 核心执行失败；调用方不得将这些失败转换为保护就绪。
#[derive(Debug, Error)]
pub enum GuardError {
    /// 文件或内核对象读取失败。
    #[error("cgroup file guard I/O: {0}")]
    Io(#[from] std::io::Error),
    /// 线协议身份不完整。
    #[error(transparent)]
    Validation(#[from] CgroupValidationError),
    /// 目标对象或内核不匹配。
    #[error("cgroup identity: {0}")]
    Identity(&'static str),
    /// 内核组件加载或 map 操作失败。
    #[error("cgroup BPF operation: {0}")]
    Bpf(String),
    /// 已登记父/子 scope 不允许覆盖。
    #[error("cgroup scope overlaps an existing registration")]
    Overlap,
    /// 有界容量耗尽。
    #[error("cgroup guard capacity exhausted: {0}")]
    Capacity(&'static str),
    /// 并发控制使用的预期代际过期。
    #[error("stale policy generation")]
    StaleGeneration,
    /// 绑定不存在。
    #[error("cgroup registration not found")]
    NotFound,
    /// 不安全或无意义的文件请求。
    #[error("invalid exact-file protection: {0}")]
    InvalidFile(&'static str),
}

/// 已解析的精确文件句柄；由可信接入方在目标文件视图内打开。
pub struct ExactFileProtection {
    file: File,
    mask: u32,
}

impl ExactFileProtection {
    /// 不接收目录、符号链接对象或空操作；内容路径权限由提供者解决。
    pub fn new(file: File, protections: FileProtections) -> Result<Self, GuardError> {
        if !file.metadata()?.is_file() {
            return Err(GuardError::InvalidFile(
                "regular file FD required; directory trees unsupported",
            ));
        }
        let mask = u32::from(protections.read)
            | (u32::from(protections.ordinary_write) << 1)
            | (u32::from(protections.delete) << 2);
        if mask == 0 {
            return Err(GuardError::InvalidFile("no requested protections"));
        }
        Ok(Self { file, mask })
    }
}

/// 仅表示这一精确对象策略的内核提交，不承诺 ACS 全部文件访问覆盖。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct CgroupCommit {
    /// 受信登记的实例 ID。
    pub registration_id: Uuid,
    /// 用于 compare-and-replace 的提交代际。
    pub generation: u32,
    /// 防止恢复时混淆相同代际的失败准备和实际提交。
    pub transaction_id: Uuid,
}

struct Binding {
    registration: RegisteredCgroup,
    domain: u32,
    generation: u32,
    transaction_id: Uuid,
    // 旧检查可能仍引用旧代际；保留对象和规则直到整个组件卸载，避免提前复用。
    held_files: Vec<File>,
    active: bool,
}

/// 与旧 Host 引擎隔离的可选执行实例；Drop 卸载其非 pinned 程序。
///
/// 所有修改要求独占可变借用；不提供未经授权的网络入口或自动容器发现。
/// 服务退出持续防护尚未接入，调用方不得把此组件当成可热恢复 daemon。
pub struct CgroupFileGuard {
    maps: HashMap<String, MapHandle>,
    _links: Vec<Link>,
    bindings: HashMap<Uuid, Binding>,
    used_roots: usize,
    used_rules: usize,
    kernel_pinned: Option<File>,
}

impl CgroupFileGuard {
    /// 加载编译时嵌入的本机 CO-RE 对象；全部 hooks 挂接成功后才返回。
    pub fn load() -> Result<Self, GuardError> {
        let active = std::fs::read_to_string("/sys/kernel/security/lsm")?;
        if !active.trim().split(',').any(|name| name == "bpf") {
            return Err(GuardError::Identity("BPF-LSM is not active"));
        }
        let mut object = ObjectBuilder::default()
            .open_memory(include_bytes!(concat!(
                env!("OUT_DIR"),
                "/cgroup_file_guard.bpf.o"
            )))
            .map_err(bpf_error)?
            .load()
            .map_err(bpf_error)?;
        let mut maps = HashMap::new();
        for (name, key, value) in MAP_ABI {
            let map = object
                .map(name)
                .ok_or_else(|| GuardError::Bpf(format!("missing {name} map")))?;
            if map.key_size() != key || map.value_size() != value {
                return Err(GuardError::Bpf(format!("{name} map ABI mismatch")));
            }
            maps.insert(
                name.to_string(),
                MapHandle::try_clone(map).map_err(bpf_error)?,
            );
        }
        let mut links = Vec::new();
        for name in HOOKS {
            let program = object
                .prog_mut(name)
                .ok_or_else(|| GuardError::Bpf(format!("missing {name} hook")))?;
            links.push(program.attach_lsm().map_err(bpf_error)?);
        }
        // 链接与独立map FD维持内核引用，不长期保留libbpf解析对象和额外程序FD。
        drop(object);
        Ok(Self {
            maps,
            _links: links,
            bindings: HashMap::new(),
            used_roots: 0,
            used_rules: 0,
            kernel_pinned: None,
        })
    }

    /// 注册互不重叠的业务根；该操作本身不激活任何文件规则。
    pub fn register(&mut self, registration: RegisteredCgroup) -> Result<Uuid, GuardError> {
        registration.check_live()?;
        let target = registration.target();
        if let Some(existing) = self.bindings.get(&target.registration_id) {
            return if existing.registration.target == *target {
                Ok(target.registration_id)
            } else {
                Err(GuardError::Overlap)
            };
        }
        for binding in self.bindings.values() {
            // 两个层级可能同时包含同一任务，当前first-match不能合并两份范围策略。
            if binding.registration.target.hierarchy != target.hierarchy {
                return Err(GuardError::Identity(
                    "mixed cgroup hierarchies in one execution instance are unsupported",
                ));
            }
            if registration
                .ancestors
                .contains(&binding.registration.target.cgroup_id.get())
                || binding
                    .registration
                    .ancestors
                    .contains(&target.cgroup_id.get())
            {
                return Err(GuardError::Overlap);
            }
        }
        if self.used_roots == MAX_CGROUP_ROOTS {
            return Err(GuardError::Capacity("root slots"));
        }
        let mut slot = Vec::with_capacity(16);
        slot.extend(target.cgroup_id.get().to_ne_bytes());
        slot.extend(target.root_level.to_ne_bytes());
        slot.extend(
            match target.hierarchy {
                agentsight_enforcement_protocol::CgroupHierarchy::V1Memory => 0_u32,
                agentsight_enforcement_protocol::CgroupHierarchy::V2Unified => 1_u32,
            }
            .to_ne_bytes(),
        );
        self.map("roots")?
            .update(
                &(self.used_roots as u32).to_ne_bytes(),
                &slot,
                MapFlags::ANY,
            )
            .map_err(bpf_error)?;
        let id = target.registration_id;
        self.used_roots += 1;
        self.bindings.insert(
            id,
            Binding {
                registration,
                domain: self.used_roots as u32,
                generation: 0,
                transaction_id: Uuid::nil(),
                held_files: Vec::new(),
                active: false,
            },
        );
        Ok(id)
    }

    /// 先准备完整精确对象集合，再替换单条有效记录；失败保留旧策略。
    ///
    /// 不检查业务已有映射，也不保证未登记的文件视图、异步请求或迁出后的访问。
    pub fn apply(
        &mut self,
        id: Uuid,
        expected: u32,
        files: Vec<ExactFileProtection>,
    ) -> Result<CgroupCommit, GuardError> {
        self.apply_resolved(
            id,
            expected,
            ResolvedFilePolicy {
                entries: files,
                transaction_id: Uuid::new_v4(),
                boundaries: Vec::new(),
                names: Vec::new(),
                held: Vec::new(),
                view_generation: self
                    .bindings
                    .get(&id)
                    .ok_or(GuardError::NotFound)?
                    .registration
                    .target
                    .file_view_generation,
            },
        )
    }

    /// 提交文件视图提供者的完整解析结果；包括运行时目录边界而非静态枚举。
    pub fn apply_resolved(
        &mut self,
        id: Uuid,
        expected: u32,
        resolved: ResolvedFilePolicy,
    ) -> Result<CgroupCommit, GuardError> {
        let binding = self.bindings.get(&id).ok_or(GuardError::NotFound)?;
        binding.registration.check_live()?;
        if resolved.view_generation != binding.registration.target.file_view_generation {
            return Err(GuardError::InvalidFile("file view generation mismatch"));
        }
        let retained = self
            .bindings
            .values()
            .map(|binding| binding.held_files.len())
            .sum::<usize>();
        let incoming = resolved.entries.len()
            + resolved.boundaries.len()
            + resolved.names.len()
            + resolved.held.len();
        if retained.saturating_add(incoming) > MAX_CGROUP_RULES {
            return Err(GuardError::Capacity(
                "retained file and directory references",
            ));
        }
        let transaction_id = resolved.transaction_id;
        if transaction_id.is_nil() {
            return Err(GuardError::InvalidFile("nil transaction identity"));
        }
        let files = resolved.entries;
        if binding.generation != expected {
            return Err(GuardError::StaleGeneration);
        }
        let generation = expected
            .checked_add(1)
            .ok_or(GuardError::Capacity("generation"))?;
        if files.is_empty() && resolved.boundaries.is_empty() {
            return Err(GuardError::InvalidFile("empty policy"));
        }
        let mut staged = BTreeMap::new();
        let objects: Vec<_> = files
            .iter()
            .map(|entry| &entry.file)
            .chain(resolved.boundaries.iter().map(|entry| &entry.file))
            .chain(resolved.names.iter().map(|entry| &entry.parent))
            .collect();
        let identities = inspect_file_objects(&objects)?;
        for (index, protection) in files.iter().enumerate() {
            let metadata = protection.file.metadata()?;
            let mut key = file_key(metadata.ino(), metadata.dev(), binding.domain, generation)?;
            key[20..24].copy_from_slice(&identities[index].allocation_generation.to_ne_bytes());
            *staged.entry(key).or_insert(0_u32) |= protection.mask;
        }
        let mut tree_masks = [0_u64; 3];
        let mut staged_trees = BTreeMap::new();
        for (index, boundary) in resolved.boundaries.iter().enumerate() {
            let metadata = boundary.file.metadata()?;
            let mut key = file_key(metadata.ino(), metadata.dev(), binding.domain, generation)?;
            key[20..24].copy_from_slice(
                &identities[files.len() + index]
                    .allocation_generation
                    .to_ne_bytes(),
            );
            let bits = staged_trees.entry(key).or_insert([0_u64; 3]);
            let bit = 1_u64 << boundary.target;
            if boundary.mask == 8 {
                bits[2] |= bit;
            } else if boundary.exclusion {
                bits[1] |= bit;
            } else {
                bits[0] |= bit;
                for (index, mask) in tree_masks.iter_mut().enumerate() {
                    if boundary.mask & (1 << index) != 0 {
                        *mask |= bit;
                    }
                }
            }
        }
        let mut staged_names = BTreeMap::new();
        for (index, entry) in resolved.names.iter().enumerate() {
            let metadata = entry.parent.metadata()?;
            let mut key = file_key(metadata.ino(), metadata.dev(), binding.domain, generation)?;
            key[20..24].copy_from_slice(
                &identities[files.len() + resolved.boundaries.len() + index]
                    .allocation_generation
                    .to_ne_bytes(),
            );
            key.extend((entry.name.len() as u32).to_ne_bytes());
            key.extend(&entry.name);
            key.resize(288, 0);
            *staged_names.entry(key).or_insert(0_u64) |= 1_u64 << entry.target;
        }
        if self.used_rules + staged.len() + staged_trees.len() + staged_names.len()
            > MAX_CGROUP_RULES
        {
            return Err(GuardError::Capacity("rules including retained generations"));
        }
        let root_id = binding.registration.target.cgroup_id.get();
        let domain = binding.domain;
        // 一旦写入便计入容量；失败的 inactive 数据不会静默清除或被后续重试覆盖。
        let mut installed: Vec<Vec<u8>> = Vec::new();
        for (key, mask) in staged {
            if let Err(error) =
                self.map("rules")?
                    .update(&key, &mask.to_ne_bytes(), MapFlags::NO_EXIST)
            {
                for key in installed {
                    if self.map("rules")?.delete(&key).is_ok() {
                        self.used_rules -= 1;
                    }
                }
                return Err(bpf_error(error));
            }
            self.used_rules += 1;
            installed.push(key);
        }
        for (key, bits) in staged_trees {
            let mut bytes = bits[0].to_ne_bytes().to_vec();
            bytes.extend(bits[1].to_ne_bytes());
            bytes.extend(bits[2].to_ne_bytes());
            if let Err(error) = self.map("trees")?.update(&key, &bytes, MapFlags::NO_EXIST) {
                self.remove_inactive(domain, generation);
                return Err(bpf_error(error));
            }
            self.used_rules += 1;
        }
        for (key, bits) in staged_names {
            if let Err(error) =
                self.map("names")?
                    .update(&key, &bits.to_ne_bytes(), MapFlags::NO_EXIST)
            {
                self.remove_inactive(domain, generation);
                return Err(bpf_error(error));
            }
            self.used_rules += 1;
        }
        let mut value = domain.to_ne_bytes().to_vec();
        value.extend(generation.to_ne_bytes());
        for mask in tree_masks {
            value.extend(mask.to_ne_bytes());
        }
        value.extend(transaction_id.as_bytes());
        if let Err(error) =
            self.map("cg_active")?
                .update(&root_id.to_ne_bytes(), &value, MapFlags::ANY)
        {
            self.remove_inactive(domain, generation);
            return Err(bpf_error(error));
        }
        let binding = self.bindings.get_mut(&id).ok_or(GuardError::NotFound)?;
        binding.generation = generation;
        binding.transaction_id = transaction_id;
        binding.active = true;
        binding
            .held_files
            .extend(files.into_iter().map(|value| value.file));
        binding
            .held_files
            .extend(resolved.boundaries.into_iter().map(|value| value.file));
        binding
            .held_files
            .extend(resolved.names.into_iter().map(|entry| entry.parent));
        binding.held_files.extend(resolved.held);
        Ok(CgroupCommit {
            registration_id: id,
            generation,
            transaction_id,
        })
    }

    /// 撤销单个 scope 的有效记录，不影响其他 scope；保留旧对象避免检查中途复用。
    pub fn detach(&mut self, id: Uuid, expected: u32) -> Result<(), GuardError> {
        let binding = self.bindings.get(&id).ok_or(GuardError::NotFound)?;
        if binding.generation != expected || !binding.active {
            return Err(GuardError::StaleGeneration);
        }
        self.map("cg_active")?
            .delete(&binding.registration.target.cgroup_id.get().to_ne_bytes())
            .map_err(bpf_error)?;
        self.bindings
            .get_mut(&id)
            .ok_or(GuardError::NotFound)?
            .active = false;
        Ok(())
    }

    /// 查询已提交且尚未撤销的策略；不把注册数量当成保护数量。
    pub fn committed(&self) -> Vec<CgroupCommit> {
        self.bindings
            .iter()
            .filter(|(_, binding)| binding.active)
            .map(|(id, binding)| CgroupCommit {
                registration_id: *id,
                generation: binding.generation,
                transaction_id: binding.transaction_id,
            })
            .collect()
    }

    /// 运行时身份读取错误累计值；非零时不能广告完整覆盖。
    pub fn identity_errors(&self) -> Result<u64, GuardError> {
        let value = self
            .map("errors")?
            .lookup(&0_u32.to_ne_bytes(), MapFlags::ANY)
            .map_err(bpf_error)?
            .ok_or_else(|| GuardError::Bpf("missing identity error counter".into()))?;
        let bytes = value
            .try_into()
            .map_err(|_| GuardError::Bpf("identity error counter ABI mismatch".into()))?;
        Ok(u64::from_ne_bytes(bytes))
    }

    // 仅回收从未激活的失败代际；已激活代际必须保持到安全引用边界。
    fn remove_inactive(&mut self, domain: u32, generation: u32) {
        for name in ["rules", "trees", "names"] {
            if let Ok(map) = self.map(name) {
                let keys: Vec<_> = map
                    .keys()
                    .filter(|key| {
                        key.len() >= 24
                            && key[12..16] == domain.to_ne_bytes()
                            && key[16..20] == generation.to_ne_bytes()
                    })
                    .collect();
                let removed = keys.iter().filter(|key| map.delete(key).is_ok()).count();
                self.used_rules = self.used_rules.saturating_sub(removed);
            }
        }
    }

    fn map(&self, name: &str) -> Result<&MapHandle, GuardError> {
        self.maps
            .get(name)
            .ok_or_else(|| GuardError::Bpf(format!("missing {name} map")))
    }
}

fn bpf_error(error: libbpf_rs::Error) -> GuardError {
    GuardError::Bpf(error.to_string())
}

fn file_key(ino: u64, dev: u64, domain: u32, generation: u32) -> Result<Vec<u8>, GuardError> {
    let major = libc::major(dev);
    let minor = libc::minor(dev);
    if major >= 4096 || minor >= 1 << 20 {
        return Err(GuardError::InvalidFile(
            "device exceeds kernel identity encoding",
        ));
    }
    let mut key = ino.to_ne_bytes().to_vec();
    key.extend(((major << 20) | minor).to_ne_bytes());
    key.extend(domain.to_ne_bytes());
    key.extend(generation.to_ne_bytes());
    key.extend(0_u32.to_ne_bytes());
    Ok(key)
}

#[cfg(test)]
#[path = "cgroup_file_guard_tests.rs"]
mod tests;
