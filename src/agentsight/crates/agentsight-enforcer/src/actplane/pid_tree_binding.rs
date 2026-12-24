//! 管理 PID 树策略的准入、发布和按域撤销。

use std::collections::HashSet;
use std::io;
use std::num::{NonZeroU32, NonZeroU64};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};

use ebpf_ifc_engine::{
    InodeGuardVal, PidTreePolicySelector, ProcessIdentity, resolve_process_identity,
};

use super::{process_adoption::Process, *};

pub(super) const MAX_TREES: usize = 8;

#[derive(Default)]
pub(super) struct Trees {
    roots: HashMap<(i32, u64), RegisteredTree>,
    published: HashSet<u32>,
    next: u64,
}

struct RegisteredTree {
    id: NonZeroU64,
    root: OwnedFd,
}

impl RegisteredTree {
    fn root_exited(&self) -> io::Result<bool> {
        let mut item = libc::pollfd {
            fd: self.root.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        // SAFETY: item is writable for exactly one pollfd; zero timeout cannot block.
        let result = unsafe { libc::poll(&mut item, 1, 0) };
        if result < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(item.revents & libc::POLLIN != 0)
    }
}

impl Trees {
    fn retire_exited(
        &mut self,
        engine: &PinnedEngine,
        bindings: &HashMap<u32, ActiveBinding>,
    ) -> io::Result<()> {
        let mut exited = Vec::new();
        for (key, tree) in &self.roots {
            if !bindings.values().any(|active| {
                active
                    .pid_tree
                    .as_ref()
                    .is_some_and(|binding| binding.tree == tree.id)
            }) && tree.root_exited()?
            {
                exited.push((*key, tree.id));
            }
        }
        for (key, id) in exited {
            engine.retire_pid_tree_counter(id)?;
            self.roots.remove(&key);
        }
        Ok(())
    }
}

#[derive(Clone)]
pub(super) struct PidTreeBinding {
    tree: NonZeroU64,
    inodes: Vec<(u64, u32)>,
    _held: PreparedFileProtection,
}

fn resolve(task: Process) -> io::Result<ProcessIdentity> {
    resolve_process_identity(task.pid, task.start)
}

fn pidfd(pid: i32) -> io::Result<OwnedFd> {
    // SAFETY: pidfd_open 接受本地 PID 和固定的零标志。
    let fd = unsafe { libc::syscall(libc::SYS_pidfd_open, pid, 0) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: 成功时内核返回一个由调用方持有的新描述符。
    Ok(unsafe { OwnedFd::from_raw_fd(fd as i32) })
}

fn owner(
    engine: &PinnedEngine,
    task: Process,
    identity: ProcessIdentity,
) -> io::Result<Option<u64>> {
    let fd = pidfd(task.pid)?;
    if resolve(task)? != identity {
        return Err(io::Error::other("PID tree member changed identity"));
    }
    let member = engine.pid_tree_owner(identity)?;
    let reserved = engine.reserved_pid_tree_owner(&fd)?;
    if member
        .zip(reserved)
        .is_some_and(|(left, right)| left != right)
    {
        return Err(io::Error::other(
            "PID tree membership conflicts with fork reservation",
        ));
    }
    Ok(member.or(reserved))
}

impl ActPlaneBackend {
    fn enroll_pid_tree(
        &self,
        request: &ApplyPolicy,
        kernel_pid: i32,
        bindings: &HashMap<u32, ActiveBinding>,
    ) -> Result<NonZeroU64, BackendError> {
        let context = |error| kernel_error("verify PID tree membership", error);
        let root = request.root_pid;
        let start = request.process_start_time;
        let conflict = || BackendError::BindingConflict(request.binding_id);
        let initial = process_adoption::process_tree(root).map_err(context)?;
        let Some(root_task) = initial
            .first()
            .copied()
            .filter(|task| task.pid == root && task.start == start)
        else {
            return Err(conflict());
        };
        let root_identity = resolve(root_task).map_err(context)?;
        if root_identity.kernel_pid != kernel_pid || kernel_pid == self.control_pid {
            return Err(conflict());
        }
        let root_key = (kernel_pid, root_identity.start_boottime);
        let mut trees = self
            .state
            .pid_trees
            .lock()
            .map_err(|_| BackendError::KernelFailure("PID tree registry poisoned".into()))?;
        trees
            .retire_exited(&self.engine, bindings)
            .map_err(context)?;
        let registered = trees.roots.get(&root_key).map(|tree| tree.id);
        let allowed = registered.map(NonZeroU64::get);
        let mut parent = root_task.parent;
        for _ in 0..16_384 {
            if parent == 0 {
                break;
            }
            let ancestor = process_adoption::read_process(parent)
                .map_err(context)?
                .ok_or_else(|| context(io::Error::other("PID tree ancestor disappeared")))?;
            if owner(&self.engine, ancestor, resolve(ancestor).map_err(context)?)
                .map_err(context)?
                .is_some()
            {
                return Err(conflict());
            }
            parent = ancestor.parent;
        }
        if parent != 0 {
            return Err(conflict());
        }
        for task in &initial {
            let identity = resolve(*task).map_err(context)?;
            let actual = owner(&self.engine, *task, identity).map_err(context)?;
            if identity.kernel_pid == self.control_pid || actual.is_some() && actual != allowed {
                return Err(conflict());
            }
        }
        let tree = match registered {
            Some(tree) => tree,
            None => {
                if trees.roots.len() >= MAX_TREES {
                    return Err(BackendError::UnsupportedEnvironment(
                        "PID tree slots exhausted".into(),
                    ));
                }
                let tree = trees
                    .next
                    .checked_add(1)
                    .and_then(NonZeroU64::new)
                    .ok_or_else(|| {
                        BackendError::UnsupportedEnvironment(
                            "PID tree identifiers exhausted".into(),
                        )
                    })?;
                let root_fd = pidfd(root).map_err(context)?;
                if resolve(root_task).map_err(context)? != root_identity {
                    return Err(conflict());
                }
                self.engine
                    .register_pid_tree_counter(tree)
                    .map_err(context)?;
                trees.next = tree.get();
                trees.roots.insert(
                    root_key,
                    RegisteredTree {
                        id: tree,
                        root: root_fd,
                    },
                );
                tree
            }
        };
        let mut snapshot = initial;
        let mut seen = HashMap::new();
        for _ in 0..4 {
            for task in snapshot {
                if seen.len() >= 16_384 && !seen.contains_key(&(task.pid, task.start)) {
                    return Err(context(io::Error::other(
                        "PID tree coverage exceeds observation bound",
                    )));
                }
                seen.insert((task.pid, task.start), task);
                if process_adoption::read_process(task.pid).map_err(context)? != Some(task) {
                    continue;
                }
                let identity = resolve(task).map_err(context)?;
                if identity.kernel_pid == self.control_pid {
                    return Err(conflict());
                }
                match owner(&self.engine, task, identity).map_err(context)? {
                    Some(actual) if actual == tree.get() => {}
                    Some(_) => return Err(conflict()),
                    None => self
                        .engine
                        .enroll_pid_tree_member(identity, tree)
                        .map_err(context)?,
                }
            }
            snapshot = process_adoption::process_tree(root).map_err(context)?;
            if !snapshot
                .first()
                .is_some_and(|task| task.pid == root && task.start == start)
            {
                return Err(conflict());
            }
            let mut covered = true;
            for task in snapshot.iter().chain(seen.values()) {
                let Some(current) = process_adoption::read_process(task.pid).map_err(context)?
                else {
                    continue;
                };
                if current.start != task.start {
                    continue;
                }
                let identity = resolve(current).map_err(context)?;
                match owner(&self.engine, current, identity).map_err(context)? {
                    Some(actual) if actual == tree.get() => {}
                    Some(_) => return Err(conflict()),
                    None => covered = false,
                }
            }
            if covered && resolve(root_task).map_err(context)? == root_identity {
                return Ok(tree);
            }
        }
        Err(context(io::Error::other(
            "PID tree did not reach verified coverage",
        )))
    }

    pub(super) fn install_pid_tree_locked(
        &self,
        bindings: &mut HashMap<u32, ActiveBinding>,
        prepared: PreparedBinding,
    ) -> Result<Binding, BackendError> {
        let PreparedBinding {
            request,
            kernel_pid,
            procfs_start_time_bias,
            file_protection,
            ..
        } = prepared;
        let prepared = file_protection
            .ok_or_else(|| BackendError::CompileFailure("structured policy missing".into()))?;
        let binding_id = request.binding_id;
        let domain = NonZeroU32::new(domain_id(binding_id))
            .ok_or(BackendError::BindingConflict(binding_id))?;
        if bindings.contains_key(&domain.get()) {
            return Err(BackendError::BindingConflict(binding_id));
        }
        let mut guards = HashMap::new();
        for record in &prepared.topology.direct_targets {
            let target = &prepared.policy.targets[record.target_id as usize - 1];
            if target.kind != FileProtectionTargetKind::ExactFile
                || !(target.read || target.ordinary_write)
            {
                continue;
            }
            let entry = guards
                .entry((record.path.identity.ino, record.path.identity.dev))
                .or_insert(InodeGuardVal {
                    flags: 0,
                    domain_id: domain.get(),
                    rule_id: record.target_id,
                    _pad: 0,
                });
            entry.flags |= (u32::from(target.read) * INODE_GUARD_READ)
                | (u32::from(target.ordinary_write) * INODE_GUARD_WRITE);
        }
        for &(ino, dev) in guards.keys() {
            if self
                .engine
                .pid_tree_inode_owner(ino, dev)
                .map_err(|error| kernel_error("query PID tree inode", error))?
                .is_some()
            {
                return Err(BackendError::BindingConflict(binding_id));
            }
        }
        let tree = self.enroll_pid_tree(&request, kernel_pid, bindings)?;
        if bindings.values().any(|active| {
            active
                .pid_tree
                .as_ref()
                .is_some_and(|binding| binding.tree == tree)
        }) {
            return Err(BackendError::BindingConflict(binding_id));
        }
        let mut trees = self
            .state
            .pid_trees
            .lock()
            .map_err(|_| BackendError::KernelFailure("PID tree registry poisoned".into()))?;
        if trees.published.contains(&domain.get()) {
            return Err(BackendError::BindingConflict(binding_id));
        }
        if trees.published.len() >= 4096 {
            return Err(BackendError::UnsupportedEnvironment(
                "PID policy domain history exhausted".into(),
            ));
        }
        let reasons = std::iter::once(String::new())
            .chain(
                prepared
                    .policy
                    .targets
                    .iter()
                    .enumerate()
                    .map(|(index, target)| {
                        format!(
                            "structured file protection target {} ({})",
                            index + 1,
                            target.path
                        )
                    }),
            )
            .collect();
        let rule_names = std::iter::once(String::new())
            .chain(
                (1..=prepared.policy.targets.len())
                    .map(|target| format!("file-protection-target-{target}")),
            )
            .collect();
        let mut active = ActiveBinding {
            binding: Binding {
                request,
                state: BindingState::Enforced,
                message: None,
                domain_id: Some(domain.get()),
            },
            credential_policy: None,
            kernel_pid,
            procfs_start_time_bias,
            reasons,
            rule_names,
            label_names: HashMap::new(),
            inode_policy: InodePolicy::default(),
            file_protection: None,
            pid_tree: Some(PidTreeBinding {
                tree,
                inodes: guards.keys().copied().collect(),
                _held: prepared.clone(),
            }),
        };
        let result = (|| {
            let staged = prepared.stage(
                &self.engine,
                domain.get(),
                binding_id,
                &active.binding.request.policy_revision,
            )?;
            for ((ino, dev), guard) in guards {
                self.engine
                    .insert_pid_tree_inode(ino, dev, guard)
                    .map_err(|error| kernel_error("stage PID tree inode", error))?;
            }
            active.file_protection = Some(Arc::new(Mutex::new(staged.activate()?)));
            let map = self
                .engine
                .open_pid_tree_policy_map()
                .map_err(|error| kernel_error("open PID tree selector", error))?;
            PidTreePolicySelector::new(&map)
                .and_then(|selector| selector.publish(tree, domain))
                .map_err(|error| kernel_error("publish PID tree policy", error))
        })();
        if let Err(error) = result {
            if let Err(cleanup) = self.cleanup_pid_tree_binding(domain.get(), &active) {
                active.binding.state = BindingState::Failed;
                active.binding.message = Some(cleanup.to_string());
                bindings.insert(domain.get(), active);
                return Err(activation_error_with_cleanup(
                    error,
                    vec![cleanup.to_string()],
                ));
            }
            return Err(error);
        }
        trees.published.insert(domain.get());
        let result = active.binding.clone();
        bindings.insert(domain.get(), active);
        Ok(result)
    }

    pub(super) fn cleanup_pid_tree_binding(
        &self,
        domain: u32,
        active: &ActiveBinding,
    ) -> Result<(), BackendError> {
        let binding = active
            .pid_tree
            .as_ref()
            .ok_or_else(|| BackendError::KernelFailure("PID tree binding missing".into()))?;
        let id = NonZeroU32::new(domain)
            .ok_or_else(|| BackendError::KernelFailure("invalid PID tree domain".into()))?;
        let map = self
            .engine
            .open_pid_tree_policy_map()
            .map_err(|error| kernel_error("open PID tree selector", error))?;
        PidTreePolicySelector::new(&map)
            .and_then(|selector| selector.withdraw(binding.tree, id))
            .map_err(|error| kernel_error("withdraw PID tree policy", error))?;
        if let Some(staged) = &active.file_protection {
            staged
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner)
                .deactivate_and_cleanup()?;
        } else {
            self.engine
                .clear_retired_pid_policy(domain)
                .map_err(|error| kernel_error("clean partial PID policy generation", error))?;
        }
        for &(ino, dev) in &binding.inodes {
            self.engine
                .remove_pid_tree_inode(ino, dev, domain)
                .map_err(|error| kernel_error("remove PID tree inode", error))?;
        }
        Ok(())
    }
}
