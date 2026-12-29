// SPDX-License-Identifier: GPL-2.0
// 独立候选模块使未启用会话的容器与旧 pinned ABI 保持原样。
#include "session_guard.h"

// Only a synchronous SO_PEERCRED query by the holder may resolve an accepted
// socket. The peer PID number visible to the holder can be zero across PID namespaces.
struct carrier_query {
    __u64 ns_dev, ns_ino;
    __u32 tid, instance;
    __u64 start, memory_id;
    __u32 tgid, local_pid, pidns, level;
};
struct { __uint(type, BPF_MAP_TYPE_ARRAY); __uint(max_entries, 1); __type(key, __u32); __type(value, struct carrier_query); } carrier_peer SEC(".maps");

SEC("lsm/socket_getsockopt")
int BPF_PROG(session_peer, struct socket *sock, int level, int optname, int ret)
{
    if (ret || level != 1 || optname != 17) return ret; // SOL_SOCKET, SO_PEERCRED on x86_64
    __u32 zero = 0;
    struct carrier_query *query = bpf_map_lookup_elem(&carrier_peer, &zero);
    struct bpf_pidns_info info = {};
    if (!query || !query->tid ||
        bpf_get_ns_current_pid_tgid(query->ns_dev, query->ns_ino, &info, sizeof(info)) ||
        info.pid != query->tid) return ret;
    query->tid = 0;

    // sk_peer_pid retains the connecting process's struct pid across PID reuse.
    struct pid *pid = BPF_CORE_READ(sock, sk, sk_peer_pid);
    struct hlist_node *node = pid ? BPF_CORE_READ(pid, tasks[0].first) : NULL;
    if (!node) return ret;
    struct task_struct *leader = NULL;
    __u32 offset = __builtin_preserve_field_info(leader->pid_links[0], 0);
    leader = (void *)((char *)node - offset);
    if (BPF_CORE_READ(leader, thread_pid) != pid || BPF_CORE_READ(leader, group_leader) != leader)
        return ret;
    struct instance_key key = { .start = BPF_CORE_READ(leader, start_boottime), .tgid = BPF_CORE_READ(leader, tgid) };
    // Discovery is requested only for automatic binding. Read the exact
    // memory root and innermost PID from the same live socket peer.
    if (query->tgid) {
        query->tgid = 0;
        __u32 depth = BPF_CORE_READ(pid, level);
        struct upid number = {};
        if (depth >= 32 || bpf_probe_read_kernel(&number, sizeof(number), &pid->numbers[depth]) || !number.ns)
            return ret;
        struct cgroup *cg = session_memory_group(BPF_CORE_READ(leader, cgroups));
        int index = cg ? BPF_CORE_READ(cg, level) : -1;
        __u64 id = 0;
        __u32 base = __builtin_preserve_field_info(cg->ancestor_ids, 0);
        if (index < 0 || index >= 4096 ||
            bpf_probe_read_kernel(&id, sizeof(id), (char *)cg + base + (__u64)index * 8))
            return ret;
        if (BPF_CORE_READ(leader, thread_pid) != pid || BPF_CORE_READ(leader, signal, live.counter) <= 0)
            return ret;
        query->start = key.start;
        query->memory_id = id;
        query->local_pid = number.nr;
        query->pidns = BPF_CORE_READ(number.ns, ns.inum);
        query->level = depth;
        query->tgid = key.tgid;
        return ret;
    }
    struct instance_value *instance = bpf_map_lookup_elem(&runtime_instances, &key);
    if (!instance || !local_task_pid(leader, instance) || instance->domain != session_domain(leader))
        return ret;
    if (BPF_CORE_READ(leader, thread_pid) == pid && BPF_CORE_READ(leader, signal, live.counter) > 0)
        query->instance = instance->instance;
    return ret;
}

static __always_inline int session_file(struct file *file, __u32 operation)
{
    struct dentry *entry = BPF_CORE_READ(file, f_path.dentry);
    struct inode *inode = entry ? BPF_CORE_READ(entry, d_inode) : NULL;
    __u16 mode = inode ? BPF_CORE_READ(inode, i_mode) : 0;
    if ((mode & 0170000) != 0100000) return 0;
    return session_check(entry, operation, false);
}
SEC("lsm/file_open")
int BPF_PROG(session_open, struct file *file, int ret)
{
    if (ret) return ret;
    unsigned int flags = BPF_CORE_READ(file, f_flags);
    if (flags & 010000000) return 0;
    __u32 operation = (flags & 3) == 0 ? 1 : (flags & 3) == 1 ? 2 : 3;
    if (flags & 01000) operation |= 2;
    return session_file(file, operation);
}
SEC("lsm/file_permission")
int BPF_PROG(session_permission, struct file *file, int mask, int ret)
{
    return ret ? ret : session_file(file, ((mask & 4) ? 1 : 0) | ((mask & 2) ? 2 : 0));
}
SEC("lsm/path_unlink")
int BPF_PROG(session_unlink, const struct path *dir, struct dentry *entry, int ret)
{
    return ret ? ret : session_check(entry, 4, false);
}
SEC("lsm/path_rmdir")
int BPF_PROG(session_rmdir, const struct path *dir, struct dentry *entry, int ret)
{
    return ret ? ret : session_check(entry, 4, true);
}
SEC("lsm/path_truncate")
int BPF_PROG(session_truncate, const struct path *path, int ret)
{
    return ret ? ret : session_check(BPF_CORE_READ(path, dentry), 2, false);
}
SEC("lsm/inode_setattr")
int BPF_PROG(session_setattr, struct dentry *entry, struct iattr *attr, int ret)
{
    if (ret) return ret;
    return (BPF_CORE_READ(attr, ia_valid) & 8) ? session_check(entry, 2, false) : 0;
}
SEC("lsm/inode_create")
int BPF_PROG(session_create, struct inode *dir, struct dentry *entry, umode_t mode, int ret)
{
    return ret ? ret : session_check(entry, 2, false);
}
SEC("lsm/inode_mkdir")
int BPF_PROG(session_mkdir, struct inode *dir, struct dentry *entry, umode_t mode, int ret)
{
    return ret ? ret : session_check(entry, 2, false);
}
SEC("lsm/path_rename")
int BPF_PROG(session_rename, const struct path *old_dir, struct dentry *old_entry,
    const struct path *new_dir, struct dentry *new_entry,
#ifdef RENAME_HAS_FLAGS
    unsigned int flags,
#endif
    int ret)
{
    if (ret) return ret;
    struct inode *inode = BPF_CORE_READ(old_entry, d_inode);
    bool directory = inode && (BPF_CORE_READ(inode, i_mode) & 0170000) == 0040000;
    int denied = session_check(old_entry, 4 | SESSION_MOVE, directory);
    if (denied) return denied;
    denied = session_check(new_entry, 2 | 4 | SESSION_MOVE, directory);
    if (denied) return denied;
    return session_check(BPF_CORE_READ(new_dir, dentry), 2, false);
}
SEC("lsm/path_link")
int BPF_PROG(session_link, struct dentry *old_entry, const struct path *new_dir, struct dentry *new_entry, int ret)
{
    if (ret) return ret;
    int denied = session_check(old_entry, 1 | 4, true);
    return denied ? denied : session_check(BPF_CORE_READ(new_dir, dentry), 2, false);
}
SEC("lsm/path_symlink")
int BPF_PROG(session_symlink, const struct path *dir, struct dentry *entry, const char *name, int ret)
{
    if (ret) return ret;
    // 未实现符号链接拓扑，不允许在受管目录内引入绕过解析的链接。
    return session_check(BPF_CORE_READ(dir, dentry), 7, true);
}
static __always_inline int session_mapping(struct file *file, unsigned long prot, bool shared)
{
    // Private writes change anonymous copies, never the backing file.
    return session_file(file, ((prot & 7) ? 1 : 0) | (((prot & 2) && shared) ? 2 : 0));
}
SEC("lsm/mmap_file")
int BPF_PROG(session_mmap, struct file *file, unsigned long reqprot, unsigned long prot, unsigned long flags, int ret)
{
    if (ret || !file) return ret;
    return session_mapping(file, prot, flags & 1); // MAP_SHARED
}
SEC("lsm/file_mprotect")
int BPF_PROG(session_mprotect, struct vm_area_struct *vma, unsigned long reqprot, unsigned long prot, int ret)
{
    if (ret || !vma || !(prot & 7)) return ret;
    struct file *file = BPF_CORE_READ(vma, vm_file);
    if (!file) return 0;
    unsigned long flags = 0;
    if ((prot & 2) && BPF_CORE_READ_INTO(&flags, vma, vm_flags))
        return session_mapping(file, prot, true);
    return session_mapping(file, prot, flags & 8); // VM_SHARED
}
SEC("lsm/file_ioctl")
int BPF_PROG(session_ioctl, struct file *file, unsigned int cmd, unsigned long arg, int ret)
{
    if (ret) return ret;
    // 修改分配代际会破坏真实目录身份键；不能允许受管目录用 SETVERSION 解除范围。
    if (cmd == 0x40087602U || cmd == 0x40047602U)
        return session_check(BPF_CORE_READ(file, f_path.dentry), 7, true);
    return 0;
}
SEC("raw_tp/sched_process_fork")
int session_fork(struct bpf_raw_tracepoint_args *ctx)
{
    struct task_struct *parent = (void *)ctx->args[0], *child = (void *)ctx->args[1];
    if (!parent || !child) return 0;
    // Runtime 自有线程需要按任务重新打标，不能永久继承线程池创建者。
    if (BPF_CORE_READ(parent, tgid) == BPF_CORE_READ(child, tgid)) return 0;
    __u32 domain = session_domain(parent);
    if (!domain) return 0;
    struct session_tag tag = task_session(parent, domain);
    tag.source = 2;
    struct task_key key = session_task_key(child);
    if (bpf_map_update_elem(&inherited_sessions, &key, &tag, BPF_NOEXIST)) session_error();
    return 0;
}
SEC("lsm/bprm_check_security")
int BPF_PROG(session_exec_prepare, struct linux_binprm *bprm, int ret)
{
    if (ret) return ret;
    struct task_struct *task = (void *)bpf_get_current_task();
    __u64 pointer = (__u64)task;
    // 每次尝试先清除旧的失败 exec 快照，不能将上一次会话带入后续成功 exec。
    bpf_map_delete_elem(&pending_exec, &pointer);
    __u32 domain = session_domain(task);
    if (!domain) return 0;
    struct session_tag tag = task_session(task, domain);
    if (!tag.valid) return 0;
    tag.source = 2;
    if (bpf_map_update_elem(&pending_exec, &pointer, &tag, BPF_ANY)) { session_error(); return -EPERM; }
    return 0;
}
SEC("raw_tp/sched_process_exec")
int session_exec(struct bpf_raw_tracepoint_args *ctx)
{
    struct task_struct *task = (void *)ctx->args[0];
    if (!task) return 0;
    __u64 pointer = (__u64)task;
    struct session_tag *pending = bpf_map_lookup_elem(&pending_exec, &pointer);
    if (pending) {
        struct session_tag tag = *pending;
        struct task_key key = session_task_key(task);
        // 非主线程 exec 会重建组身份，在真正切换后使用新的启动身份键。
        if (bpf_map_update_elem(&inherited_sessions, &key, &tag, BPF_ANY)) session_error();
        bpf_map_delete_elem(&pending_exec, &pointer);
    }
    return 0;
}
SEC("raw_tp/sched_process_exit")
int session_exit(struct bpf_raw_tracepoint_args *ctx)
{
    struct task_struct *task = (void *)ctx->args[0];
    if (!task) return 0;
    struct task_key key = session_task_key(task);
    bpf_map_delete_elem(&inherited_sessions, &key);
    __u64 pointer = (__u64)task;
    bpf_map_delete_elem(&pending_exec, &pointer);
    struct task_struct *leader = BPF_CORE_READ(task, group_leader);
    // 最后一个线程退出才结束实例；主线程提前退出不能让其他线程丢失授权。
    int live = 0;
    bool verified = !BPF_CORE_READ_INTO(&live, task, signal, live.counter);
    if (leader && (!verified || live == 0)) {
        struct instance_key instance_key = { .tgid = BPF_CORE_READ(task, tgid), .start = BPF_CORE_READ(leader, start_boottime) };
        struct instance_value *instance = bpf_map_lookup_elem(&runtime_instances, &instance_key);
        if (instance) {
            __u32 id = instance->instance;
            struct runtime_lifecycle *lifecycle = bpf_map_lookup_elem(&instance_lifecycle, &id);
            if (lifecycle) {
                if (verified) *(volatile __u32 *)&lifecycle->state = 2;
                else *(volatile __u32 *)&lifecycle->uncertain = 1;
            }
            bpf_map_delete_elem(&observed_instances, &id);
        }
    }
    return 0;
}
// exec 不用数字 PID 重建身份，task 生命周期键保留 fork 时的原始授权。
char LICENSE[] SEC("license") = "GPL";
