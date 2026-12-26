//! 管理进程树到当前文件策略域的发布记录，不修改进程归属或其他树。

use std::io;
use std::num::{NonZeroU32, NonZeroU64};

use libbpf_rs::{MapFlags, MapHandle, MapType};

use crate::{
    err, ignore_missing_remove, map_get_optional, pinned_hash_map, FileId, InodeGuardVal,
    PinnedEngine, BPF_NOEXIST,
};

pub(super) fn attach_membership(
    bpf: &mut aya::Ebpf,
    links: &mut Vec<(String, aya::programs::links::FdLink)>,
) -> io::Result<()> {
    use aya::programs::{Lsm, RawTracePoint};
    for (name, event) in [
        ("pid_tree_fork", "sched_process_fork"),
        ("pid_tree_free", "sched_process_free"),
    ] {
        let program: &mut RawTracePoint = bpf
            .program_mut(name)
            .ok_or_else(|| err(format!("missing {name}")))?
            .try_into()
            .map_err(|error| err(format!("{name}: {error}")))?;
        program
            .load()
            .map_err(|error| err(format!("load {name}: {error}")))?;
        program
            .attach(event)
            .map_err(|error| err(format!("attach {name}: {error}")))?;
    }
    let btf = aya::Btf::from_sys_fs().map_err(|error| err(format!("PID tree BTF: {error}")))?;
    let name = "pid_tree_reserve";
    let program: &mut Lsm = bpf
        .program_mut(name)
        .ok_or_else(|| err(format!("missing {name}")))?
        .try_into()
        .map_err(|error| err(format!("{name}: {error}")))?;
    program
        .load("task_alloc", &btf)
        .map_err(|error| err(format!("load {name}: {error}")))?;
    let id = program
        .attach()
        .map_err(|error| err(format!("attach {name}: {error}")))?;
    let link = program
        .take_link(id)
        .map_err(|error| err(format!("own {name}: {error}")))?;
    links.push((name.to_string(), link.into()));
    Ok(())
}

#[repr(C)]
#[derive(Clone, Copy)]
struct MemberKey {
    start_boottime: u64,
    tgid: i32,
    reserved: u32,
}
// SAFETY: BPF 键包含显式保留字段，没有隐式填充。
unsafe impl aya::Pod for MemberKey {}

impl From<crate::ProcessIdentity> for MemberKey {
    fn from(identity: crate::ProcessIdentity) -> Self {
        Self {
            start_boottime: identity.start_boottime,
            tgid: identity.kernel_pid,
            reserved: 0,
        }
    }
}

/// 一棵进程树只有一个活动域；调用方必须持有独占运行时锁并串行化发布和撤销。
#[derive(Debug)]
pub struct PidTreePolicySelector<'a> {
    map: &'a MapHandle,
}

impl<'a> PidTreePolicySelector<'a> {
    /// 校验活动域表布局。此接口不初始化或迁移旧的 pin 对象。
    pub fn new(map: &'a MapHandle) -> io::Result<Self> {
        if map.map_type() != MapType::Hash || map.key_size() != 8 || map.value_size() != 4 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "invalid PID tree active-domain map layout",
            ));
        }
        Ok(Self { map })
    }

    /// 发布已完成暂存的域，拒绝覆盖另一份活动策略。
    pub fn publish(&self, tree: NonZeroU64, domain: NonZeroU32) -> io::Result<()> {
        self.map
            .update(
                &tree.get().to_ne_bytes(),
                &domain.get().to_ne_bytes(),
                MapFlags::NO_EXIST,
            )
            .map_err(|error| io::Error::other(format!("publish PID tree domain: {error}")))
    }

    /// 仅在当前值匹配时撤销；旧请求或重复撤销返回 `false`。
    /// 内核只读取此表，所有写入方必须共用同一个运行时锁。
    pub fn withdraw(&self, tree: NonZeroU64, domain: NonZeroU32) -> io::Result<bool> {
        let key = tree.get().to_ne_bytes();
        let active = self
            .map
            .lookup(&key, MapFlags::ANY)
            .map_err(|error| io::Error::other(format!("query PID tree domain: {error}")))?;
        if active.as_deref() != Some(domain.get().to_ne_bytes().as_slice()) {
            return Ok(false);
        }
        self.map
            .delete(&key)
            .map_err(|error| io::Error::other(format!("withdraw PID tree domain: {error}")))?;
        Ok(true)
    }
}

impl PinnedEngine {
    /// 判断独立进程树所需的创建阶段钩子和活动域表是否存在。
    pub fn supports_pid_tree_policies(&self) -> bool {
        self.paths.link("pid_tree_reserve").exists()
            && self.paths.map("te_pid_tree_active").exists()
    }

    /// 查询由完整内核进程身份标识的显式树归属。
    pub fn pid_tree_owner(&self, identity: crate::ProcessIdentity) -> io::Result<Option<u64>> {
        let members = pinned_hash_map::<MemberKey, u64>(&self.paths, "te_pid_members")?;
        map_get_optional(&members, &identity.into(), "query PID tree membership")
    }

    /// 登记进程树成员；并发 fork 登记同一个身份时接受相同归属，但不覆盖其他树。
    pub fn enroll_pid_tree_member(
        &self,
        identity: crate::ProcessIdentity,
        tree: NonZeroU64,
    ) -> io::Result<()> {
        let mut members = pinned_hash_map::<MemberKey, u64>(&self.paths, "te_pid_members")?;
        let key = identity.into();
        match members.insert(key, tree.get(), BPF_NOEXIST) {
            Ok(()) => Ok(()),
            Err(error) => {
                if map_get_optional(&members, &key, "check concurrent PID tree enrollment")?
                    == Some(tree.get())
                {
                    Ok(())
                } else {
                    Err(err(format!(
                        "register PID tree member {}: {error}",
                        identity.kernel_pid
                    )))
                }
            }
        }
    }

    /// 登记诊断计数器；成员表满时额外检查创建阶段的归属预留。
    pub fn register_pid_tree_counter(&self, tree: NonZeroU64) -> io::Result<()> {
        let mut counters = pinned_hash_map::<u64, u64>(&self.paths, "te_pid_tree_loss")?;
        counters
            .insert(tree.get(), 0, BPF_NOEXIST)
            .map_err(|error| err(format!("register PID tree counter: {error}")))
    }

    /// 回收已退出且没有活动策略的树的诊断槽位，树标识本身不能复用。
    pub fn retire_pid_tree_counter(&self, tree: NonZeroU64) -> io::Result<()> {
        let mut counters = pinned_hash_map::<u64, u64>(&self.paths, "te_pid_tree_loss")?;
        ignore_missing_remove(counters.remove(&tree.get()), "retire PID tree diagnostics")
    }

    /// 用稳定进程描述符查询创建阶段保留的归属。
    pub fn reserved_pid_tree_owner(
        &self,
        pidfd: &impl std::os::fd::AsRawFd,
    ) -> io::Result<Option<u64>> {
        let reservations = MapHandle::from_pinned_path(self.paths.map("te_pid_reserved"))
            .map_err(|error| err(format!("open PID tree reservations: {error}")))?;
        reservations
            .lookup(&pidfd.as_raw_fd().to_ne_bytes(), MapFlags::ANY)
            .map_err(|error| err(format!("query PID tree reservation: {error}")))?
            .map(|bytes| {
                bytes
                    .try_into()
                    .map(u64::from_ne_bytes)
                    .map_err(|_| err("invalid PID tree reservation layout"))
            })
            .transpose()
    }

    /// 为结构化策略写入独占 inode 项，其他活动域的项目不可覆盖。
    pub fn insert_pid_tree_inode(
        &self,
        ino: u64,
        dev: u32,
        guard: InodeGuardVal,
    ) -> io::Result<()> {
        let mut guards = pinned_hash_map::<FileId, InodeGuardVal>(&self.paths, "te_inode_guard")?;
        guards
            .insert(FileId { ino, dev, _pad: 0 }, guard, BPF_NOEXIST)
            .map_err(|error| {
                err(format!(
                    "register exclusive PID tree inode {ino}:{dev}: {error}"
                ))
            })
    }

    /// 查询独占 inode 的当前所有者。
    pub fn pid_tree_inode_owner(&self, ino: u64, dev: u32) -> io::Result<Option<u32>> {
        let guards = pinned_hash_map::<FileId, InodeGuardVal>(&self.paths, "te_inode_guard")?;
        Ok(map_get_optional(
            &guards,
            &FileId { ino, dev, _pad: 0 },
            "query exclusive inode",
        )?
        .map(|guard| guard.domain_id))
    }

    /// 在独占运行时锁下删除仍归指定域所有的 inode 项；不存在视作已经清理。
    pub fn remove_pid_tree_inode(&self, ino: u64, dev: u32, domain: u32) -> io::Result<()> {
        let mut guards = pinned_hash_map::<FileId, InodeGuardVal>(&self.paths, "te_inode_guard")?;
        let key = FileId { ino, dev, _pad: 0 };
        if map_get_optional(&guards, &key, "verify inode owner before cleanup")?
            .is_some_and(|guard| guard.domain_id == domain)
        {
            ignore_missing_remove(guards.remove(&key), "remove exclusive PID tree inode")?;
        }
        Ok(())
    }

    /// 已撤销选择器之后，回收暂存失败可能留下的本域策略键。
    pub fn clear_retired_pid_policy(&self, domain: u32) -> io::Result<()> {
        use crate::{
            PolicyDomainVal, PolicyRootVal, PolicySlotKey, PolicySlotVal, PolicyStableVal,
            PolicyTargetKey, PolicyTargetVal, TreePathKey,
        };
        let mut domains =
            pinned_hash_map::<u32, PolicyDomainVal>(&self.paths, "te_policy_domains")?;
        ignore_missing_remove(domains.remove(&domain), "remove retired PID policy domain")?;
        self.remove_pid_policy_keys::<TreePathKey, PolicyRootVal>("te_policy_roots", |key| {
            key.domain_id == domain
        })?;
        self.remove_pid_policy_keys::<TreePathKey, PolicyRootVal>("te_policy_dirs", |key| {
            key.domain_id == domain
        })?;
        self.remove_pid_policy_keys::<TreePathKey, PolicyStableVal>("te_policy_stable", |key| {
            key.domain_id == domain
        })?;
        self.remove_pid_policy_keys::<PolicySlotKey, PolicySlotVal>("te_policy_slots", |key| {
            key.parent.domain_id == domain
        })?;
        self.remove_pid_policy_keys::<PolicyTargetKey, PolicyTargetVal>(
            "te_policy_targets",
            |key| key.domain_id == domain,
        )
    }

    fn remove_pid_policy_keys<K: aya::Pod + Copy, V: aya::Pod>(
        &self,
        name: &str,
        owned: impl Fn(&K) -> bool,
    ) -> io::Result<()> {
        let mut map = pinned_hash_map::<K, V>(&self.paths, name)?;
        let keys = map
            .keys()
            .collect::<Result<Vec<_>, _>>()
            .map_err(|error| err(format!("list {name}: {error}")))?;
        for key in keys.iter().filter(|key| owned(key)) {
            ignore_missing_remove(map.remove(key), name)?;
        }
        Ok(())
    }

    /// 打开独立进程树策略的活动域表；旧的内核对象不会被升级或重置。
    pub fn open_pid_tree_policy_map(&self) -> io::Result<MapHandle> {
        MapHandle::from_pinned_path(self.paths.map("te_pid_tree_active"))
            .map_err(|error| io::Error::other(format!("open PID tree active-domain map: {error}")))
    }
}
