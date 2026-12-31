//! cgroup v1/v2 文件执行组件：真实根登记、同挂载目录边界和原子代际提交。
//!
//! 原生UDS接线仍对完整预检/恢复缺失保持失败；不能据组件提交承诺完整生产防护。

use std::collections::HashMap;
use std::fs::File;

use agentsight_enforcement_protocol::{CgroupValidationError, FileProtections};
use libbpf_rs::{Link, MapFlags, MapHandle, ObjectBuilder};
use thiserror::Error;
use uuid::Uuid;

mod audit;
use audit::AuditCollector;
pub(crate) use audit::KernelAuditEvent;
mod commit;
mod file_identity;
mod identity;
pub use file_identity::{FileObjectIdentity, inspect_file_objects};
mod kernel_identity;
mod lifetime;
mod observed_identity;
pub use lifetime::KernelCgroupState;
pub(crate) use observed_identity::{SiblingObserver, containerd_leaf};
mod provider;
pub use identity::{RegisteredCgroup, current_boot_id};
pub use provider::{RegisteredFileView, ResolvedFilePolicy, open_directory};

/// 单个内核实例中支持的互不重叠目标数量；注册槽在卸载前不复用。
pub const MAX_CGROUP_ROOTS: usize = 8;
/// 包含未回收旧代际的最大精确文件规则数；满载时拒绝更新并保留旧策略。
pub const MAX_CGROUP_RULES: usize = 4096;
pub(super) const MAP_ABI: [(&str, u32, u32); 8] = [
    ("roots", 4, 16),
    ("cg_active", 8, 48),
    ("rules", 24, 4),
    ("trees", 24, 24),
    ("names", 288, 8),
    ("errors", 4, 8),
    ("audit_events", 0, 0),
    ("audit_dropped", 4, 8),
];
pub(super) const HOOKS: [&str; 12] = [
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
    "cg_setattr",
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
    /// 不能取得可靠的无挂载核验结果。
    #[error("cgroup observation unavailable: {0}")]
    ObservationUnavailable(&'static str),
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
    /// The workload path has no mapped root for its owning mount.
    #[error("no file view for workload path {0}")]
    FileViewUnavailable(String),
    /// One directory tree cannot cover more than one workload mount.
    #[error("directory tree {target} crosses workload mount {mount}")]
    CrossMountTree {
        /// Requested directory tree root.
        target: String,
        /// First nested mount that prevents full tree coverage.
        mount: String,
    },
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
    audit: AuditCollector,
}

impl CgroupFileGuard {
    /// 加载编译时嵌入的本机 CO-RE 对象；全部 hooks 挂接成功后才返回。
    pub fn load() -> Result<Self, GuardError> {
        let active = std::fs::read_to_string("/sys/kernel/security/lsm")?;
        if !active.trim().split(',').any(|name| name == "bpf") {
            return Err(GuardError::Identity("BPF-LSM is not active"));
        }
        Self::load_hooks()
    }

    /// Requires a real LSM callback without relying on securityfs in the container.
    pub(crate) fn load_observed() -> Result<Self, GuardError> {
        observed_identity::verify_lsm_callback()?;
        Self::load_hooks()
    }

    fn load_hooks() -> Result<Self, GuardError> {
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
        let audit = AuditCollector::new(
            maps.get("audit_events")
                .ok_or(GuardError::Identity("audit ring missing"))?,
        )?;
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
            audit,
        })
    }

    /// 注册互不重叠的业务根；该操作本身不激活任何文件规则。
    pub fn register(&mut self, mut registration: RegisteredCgroup) -> Result<Uuid, GuardError> {
        registration.establish_live()?;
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

    pub(crate) fn verify_registration(&self, id: Uuid) -> Result<(), GuardError> {
        self.bindings
            .get(&id)
            .ok_or(GuardError::NotFound)?
            .registration
            .check_live()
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

fn file_key(identity: FileObjectIdentity, domain: u32, generation: u32) -> Vec<u8> {
    let mut key = Vec::with_capacity(24);
    key.extend(identity.inode.to_ne_bytes());
    key.extend(identity.device.to_ne_bytes());
    key.extend(domain.to_ne_bytes());
    key.extend(generation.to_ne_bytes());
    key.extend(identity.allocation_generation.to_ne_bytes());
    key
}

#[cfg(test)]
#[path = "cgroup_file_guard_tests.rs"]
mod tests;
