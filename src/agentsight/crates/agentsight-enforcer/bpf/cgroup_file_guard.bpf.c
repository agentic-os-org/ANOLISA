// SPDX-License-Identifier: GPL-2.0
// cgroup文件执行组件；只保证声明范围，独立于旧PID/污点链路。
#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_core_read.h>
#include <bpf/bpf_tracing.h>

#define READ 1
#define WRITE 2
#define DELETE 4
#define MOVE_DIRECTORY 8
#define EPERM 1
struct root_slot { __u64 id; __u32 level; __u32 hierarchy; };
struct subject { __u32 domain; __u32 generation; __u64 tree_read; __u64 tree_write; __u64 tree_delete; __u64 transaction[2]; };
struct tree_value { __u64 includes; __u64 excludes; __u64 anchors; };
struct file_key { __u64 ino; __u32 dev; __u32 domain; __u32 generation; __u32 object_generation; };
struct name_key { struct file_key parent; __u32 length; char name[256]; __u32 pad; };
struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, 8);
    __type(key, __u32);
    __type(value, struct root_slot);
} roots SEC(".maps");
struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 8);
    __type(key, __u64);
    __type(value, struct subject);
} cg_active SEC(".maps");
struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 4096);
    __uint(map_flags, BPF_F_NO_PREALLOC);
    __type(key, struct file_key);
    __type(value, __u32);
} rules SEC(".maps");
struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(map_flags, BPF_F_NO_PREALLOC);
    __uint(max_entries, 4096);
    __type(key, struct file_key);
    __type(value, struct tree_value);
} trees SEC(".maps");
struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(map_flags, BPF_F_NO_PREALLOC);
    __uint(max_entries, 4096);
    __type(key, struct name_key);
    __type(value, __u64);
} names SEC(".maps");
// 读取身份失败单独计数，不以全节点拒绝掩盖身份未知造成非目标误伤。
struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, 1);
    __type(key, __u32);
    __type(value, __u64);
} errors SEC(".maps");
struct audit_event {
    __u64 timestamp_ns, cgroup_id, inode, pid_tgid, transaction[2];
    __u32 domain, generation, device, object_generation, operation, error, parent_identity, version;
};
struct { __uint(type, BPF_MAP_TYPE_RINGBUF); __uint(max_entries, 16384); } audit_events SEC(".maps");
struct { __uint(type, BPF_MAP_TYPE_ARRAY); __uint(max_entries, 1); __type(key, __u32); __type(value, __u64); } audit_dropped SEC(".maps");
static __always_inline void audit_loss(void)
{
    __u32 zero = 0;
    __u64 *value = bpf_map_lookup_elem(&audit_dropped, &zero);
    if (value) __sync_fetch_and_add(value, 1);
}
static __always_inline int audit_denial(struct dentry *entry, __u32 operation, struct subject policy, int result)
{
    if (!result || !policy.domain) return result;
    struct audit_event *event = bpf_ringbuf_reserve(&audit_events, sizeof(*event), 0);
    if (!event) { audit_loss(); return result; }
    __builtin_memset(event, 0, sizeof(*event));
    __u32 slot = policy.domain - 1;
    struct root_slot *root = bpf_map_lookup_elem(&roots, &slot);
    struct inode *inode = NULL;
    if (entry) inode = BPF_CORE_READ(entry, d_inode);
    if (!inode && entry) {
        struct dentry *parent = BPF_CORE_READ(entry, d_parent);
        if (parent) inode = BPF_CORE_READ(parent, d_inode);
        event->parent_identity = 1;
    }
    if (!root || !inode || BPF_CORE_READ_INTO(&event->inode, inode, i_ino)
        || BPF_CORE_READ_INTO(&event->device, inode, i_sb, s_dev)
        || BPF_CORE_READ_INTO(&event->object_generation, inode, i_generation)) {
        bpf_ringbuf_discard(event, 0); audit_loss(); return result;
    }
    event->timestamp_ns = bpf_ktime_get_ns(); event->pid_tgid = bpf_get_current_pid_tgid();
    event->cgroup_id = root->id; event->domain = policy.domain; event->generation = policy.generation;
    event->transaction[0] = policy.transaction[0]; event->transaction[1] = policy.transaction[1];
    event->operation = operation; event->error = -result; event->version = 1;
    bpf_ringbuf_submit(event, 0);
    return result;
}
static __always_inline void identity_error(void)
{
    __u32 key = 0;
    __u64 *value = bpf_map_lookup_elem(&errors, &key);
    if (value) __sync_fetch_and_add(value, 1);
}
static __always_inline int match_root(struct cgroup *memory, struct cgroup *unified, __u32 slot,
                                     struct subject *result)
{
    struct root_slot *root = bpf_map_lookup_elem(&roots, &slot);
    if (!root || !root->id || root->level >= 4096) return 0;
    struct cgroup *cg = root->hierarchy == 1 ? unified : memory;
    int level = 0;
    if (!cg || BPF_CORE_READ_INTO(&level, cg, level) || level < 0) { identity_error(); return 0; }
    if (root->level > (__u32)level) return 0;
    __u64 id = 0;
    __u32 offset = __builtin_preserve_field_info(cg->ancestor_ids, 0);
    const void *address = (const char *)cg + offset + (__u64)root->level * 8;
    if (bpf_probe_read_kernel(&id, sizeof(id), address)) { identity_error(); return 0; }
    if (id != root->id) return 0;
    struct subject *policy = bpf_map_lookup_elem(&cg_active, &id);
    if (!policy) return 0;
    // active 是 hash 单记录替换；不从可变 array 中拼接 domain 和 generation。
    *result = *policy;
    return 1;
}
static __always_inline struct subject current_subject(void)
{
    struct subject result = {};
    struct task_struct *task = (void *)bpf_get_current_task();
    struct css_set *set = NULL;
    if (BPF_CORE_READ_INTO(&set, task, cgroups) || !set) {
        identity_error(); return result;
    }
    struct cgroup *unified = BPF_CORE_READ(set, dfl_cgrp);
    struct cgroup_subsys_state *css = NULL;
    struct cgroup *memory = NULL;
    __u32 index = bpf_core_enum_value(enum cgroup_subsys_id, memory_cgrp_id);
    if (index < CGROUP_SUBSYS_COUNT && !bpf_probe_read_kernel(&css, sizeof(css), &set->subsys[index]) && css)
        (void)BPF_CORE_READ_INTO(&memory, css, cgroup);
    // 每个根明确选择v1memory或v2统一树，不能将两者的祖先身份混用。
    (void)(match_root(memory, unified, 0, &result) || match_root(memory, unified, 1, &result)
        || match_root(memory, unified, 2, &result) || match_root(memory, unified, 3, &result)
        || match_root(memory, unified, 4, &result) || match_root(memory, unified, 5, &result)
        || match_root(memory, unified, 6, &result) || match_root(memory, unified, 7, &result));
    return result;
}
static __always_inline int check(struct inode *inode, __u32 operation, struct subject policy)
{
    if (!policy.domain || !operation || !inode) return 0;
    struct file_key key = { .domain = policy.domain, .generation = policy.generation };
    if (BPF_CORE_READ_INTO(&key.ino, inode, i_ino) || BPF_CORE_READ_INTO(&key.dev, inode, i_sb, s_dev)
        || BPF_CORE_READ_INTO(&key.object_generation, inode, i_generation))
        return -EPERM;
    __u32 *mask = bpf_map_lookup_elem(&rules, &key);
    return mask && (*mask & operation) ? -EPERM : 0;
}
// A single verifier pass covers the ancestor walk even for rename and link.
// Linux 5.10 expects scalar arguments for global BPF functions.
__noinline int check_ancestors(__u64 address, __u32 domain, __u32 generation,
                               __u64 requested, __u64 excluded)
{
    struct dentry *dentry = (void *)address;
#pragma clang loop unroll(disable)
    for (int depth = 0; depth < 64; depth++) {
        struct inode *inode = NULL;
        struct dentry *parent = NULL;
        struct file_key key = { .domain = domain, .generation = generation };
        if (BPF_CORE_READ_INTO(&inode, dentry, d_inode) || !inode
            || BPF_CORE_READ_INTO(&key.ino, inode, i_ino)
            || BPF_CORE_READ_INTO(&key.dev, inode, i_sb, s_dev)
            || BPF_CORE_READ_INTO(&key.object_generation, inode, i_generation)) return -EPERM;
        struct tree_value *boundary = bpf_map_lookup_elem(&trees, &key);
        if (boundary) {
            excluded |= boundary->excludes;
            if (boundary->includes & requested & ~excluded) return -EPERM;
        }
        if (BPF_CORE_READ_INTO(&parent, dentry, d_parent) || !parent) return -EPERM;
        if (parent == dentry) return 0;
        dentry = parent;
    }
    // 无法在已支持深度内判定时拒绝，不对超深文件目录静默漏管。
    return -EPERM;
}
static __always_inline int check_tree(struct dentry *dentry, __u32 operation, struct subject policy)
{
    __u64 requested = ((operation & READ) ? policy.tree_read : 0)
        | ((operation & WRITE) ? policy.tree_write : 0) | ((operation & DELETE) ? policy.tree_delete : 0);
    if (!policy.domain || !requested || !dentry) return 0;
    __u64 address;
    if (bpf_probe_read_kernel(&address, sizeof(address), &dentry)) return -EPERM;
    // Name exclusions apply only to the original directory entry.
    __u64 excluded = 0;
    struct name_key name = {};
    struct dentry *name_parent = NULL;
    struct inode *parent_inode = NULL;
    const unsigned char *text = NULL;
    // An exact name exemption cannot move protected descendants with a directory.
    if (operation & MOVE_DIRECTORY) goto tree_walk;
    if (BPF_CORE_READ_INTO(&name_parent, dentry, d_parent) || !name_parent
        || BPF_CORE_READ_INTO(&parent_inode, name_parent, d_inode) || !parent_inode
        || BPF_CORE_READ_INTO(&name.parent.ino, parent_inode, i_ino)
        || BPF_CORE_READ_INTO(&name.parent.dev, parent_inode, i_sb, s_dev)
        || BPF_CORE_READ_INTO(&name.parent.object_generation, parent_inode, i_generation)
        || BPF_CORE_READ_INTO(&name.length, dentry, d_name.len)
        || BPF_CORE_READ_INTO(&text, dentry, d_name.name) || !text) goto tree_walk;
    if (!name.length || name.length > 255) goto tree_walk;
    name.parent.domain = policy.domain;
    name.parent.generation = policy.generation;
    if (bpf_probe_read_kernel(name.name, name.length, text)) goto tree_walk;
    __u64 *entry_exclusion = bpf_map_lookup_elem(&names, &name);
    excluded = entry_exclusion ? *entry_exclusion : 0;
tree_walk:
    return check_ancestors(address, policy.domain, policy.generation, requested, excluded);
}
static __always_inline int check_anchor(struct dentry *dentry, struct subject policy)
{
    if (!policy.domain || !(policy.tree_read | policy.tree_write | policy.tree_delete)) return 0;
    struct inode *inode = BPF_CORE_READ(dentry, d_inode);
    if (!inode) return 0;
    struct file_key key = { .domain = policy.domain, .generation = policy.generation };
    if (BPF_CORE_READ_INTO(&key.ino, inode, i_ino) || BPF_CORE_READ_INTO(&key.dev, inode, i_sb, s_dev)
        || BPF_CORE_READ_INTO(&key.object_generation, inode, i_generation)) return -EPERM;
    struct tree_value *boundary = bpf_map_lookup_elem(&trees, &key);
    return boundary && (boundary->anchors & (policy.tree_read | policy.tree_write | policy.tree_delete)) ? -EPERM : 0;
}
static __always_inline int check_entry(struct dentry *dentry, __u32 operation, struct subject policy)
{
    int denied = check(BPF_CORE_READ(dentry, d_inode), operation, policy);
    return denied ? denied : check_tree(dentry, operation, policy);
}
static __always_inline int audited_entry(struct dentry *entry, __u32 operation, struct subject policy)
{
    return audit_denial(entry, operation, policy, check_entry(entry, operation, policy));
}
static __always_inline int check_file(struct file *file, __u32 operation)
{
    struct subject policy = current_subject();
    if (!policy.domain || !operation) return 0;
    struct dentry *entry = BPF_CORE_READ(file, f_path.dentry);
    struct inode *inode = BPF_CORE_READ(entry, d_inode);
    __u16 mode = 0;
    if (!inode || BPF_CORE_READ_INTO(&mode, inode, i_mode)) return -EPERM;
    // 内容读写只针对普通文件，不能把目录枚举、管道或控制伪文件当成文件内容。
    if ((mode & 0170000) != 0100000) return 0;
    return audited_entry(entry, operation, policy);
}
SEC("lsm/file_open")
int BPF_PROG(cg_open, struct file *file, int ret)
{
    if (ret) return ret;
    unsigned int flags = BPF_CORE_READ(file, f_flags);
    if (flags & 010000000) return 0; // O_PATH 不提供内容读取。
    __u32 operation = (flags & 3) == 0 ? READ : (flags & 3) == 1 ? WRITE : READ | WRITE;
    if (flags & 01000) operation |= WRITE;
    return check_file(file, operation);
}
SEC("lsm/file_permission")
int BPF_PROG(cg_permission, struct file *file, int mask, int ret)
{
    if (ret) return ret;
    return check_file(file, ((mask & 4) ? READ : 0) | ((mask & 2) ? WRITE : 0));
}
SEC("lsm/file_ioctl")
int BPF_PROG(cg_ioctl, struct file *file, unsigned int cmd, unsigned long arg, int ret)
{
    if (ret) return ret;
    // FS_IOC_SETVERSION及compat变体可改变inode代际，不能允许目标借此绕过身份键。
    if (cmd == 0x40087602U || cmd == 0x40047602U) {
        struct subject policy = current_subject();
        struct dentry *entry = BPF_CORE_READ(file, f_path.dentry);
        // 目录边界及祖先也使用分配代际，不能通过只检查普通文件放过目录SETVERSION。
        int denied = check_anchor(entry, policy);
        return denied ? audit_denial(entry, READ | WRITE | DELETE, policy, denied)
                              : audited_entry(entry, READ | WRITE | DELETE, policy);
    }
    return 0;
}
SEC("lsm/path_unlink")
int BPF_PROG(cg_unlink, const struct path *dir, struct dentry *dentry, int ret)
{
    if (ret) return ret;
    return audited_entry(dentry, DELETE, current_subject());
}
SEC("lsm/path_rmdir")
int BPF_PROG(cg_rmdir, const struct path *dir, struct dentry *dentry, int ret)
{
    if (ret) return ret;
    struct subject policy = current_subject();
    int denied = check_anchor(dentry, policy);
    return denied ? audit_denial(dentry, READ | WRITE | DELETE, policy, denied)
                      : audited_entry(dentry, READ | WRITE | DELETE, policy);
}
SEC("lsm/path_truncate")
int BPF_PROG(cg_truncate, const struct path *path, int ret)
{
    if (ret) return ret;
    return audited_entry(BPF_CORE_READ(path, dentry), WRITE, current_subject());
}
SEC("lsm/inode_setattr")
int BPF_PROG(cg_setattr, struct dentry *entry, struct iattr *attr, int ret)
{
    if (ret) return ret;
    // 只保护内容截断，不把chmod/chown等无关属性变更一并拒绝。
    unsigned int valid = 0;
    if (BPF_CORE_READ_INTO(&valid, attr, ia_valid)) return current_subject().domain ? -EPERM : 0;
    if (!(valid & 8)) return 0; // ATTR_SIZE。
    struct subject policy = current_subject();
    if (!policy.domain) return 0;
    struct inode *inode = BPF_CORE_READ(entry, d_inode);
    __u16 mode = 0;
    if (!inode || BPF_CORE_READ_INTO(&mode, inode, i_mode)) return -EPERM;
    if ((mode & 0170000) != 0100000) return 0;
    return audited_entry(entry, WRITE, policy);
}
static __always_inline int check_rename_entry(struct dentry *entry, struct subject policy)
{
    if (!policy.domain) return 0;
    struct inode *inode = BPF_CORE_READ(entry, d_inode);
    __u16 mode = 0;
    const __u32 operation = READ | WRITE | DELETE;
    if (!inode || BPF_CORE_READ_INTO(&mode, inode, i_mode))
        return audit_denial(entry, operation, policy, -EPERM);
    int denied = check(inode, operation, policy);
    __u32 move = (mode & 0170000) == 0040000 ? MOVE_DIRECTORY : 0;
    if (!denied) denied = check_tree(entry, operation | move, policy);
    return audit_denial(entry, operation, policy, denied);
}
SEC("lsm/path_rename")
int BPF_PROG(cg_rename, const struct path *old_dir, struct dentry *old_dentry,
             const struct path *new_dir, struct dentry *new_dentry,
#ifdef RENAME_HAS_FLAGS
             unsigned int flags,
#endif
             int ret)
{
    if (ret) return ret;
    struct subject policy = current_subject();
    int denied = check_anchor(old_dentry, policy);
    if (denied) return audit_denial(old_dentry, READ | WRITE | DELETE, policy, denied);
    denied = check_anchor(new_dentry, policy);
    if (denied) return audit_denial(new_dentry, READ | WRITE | DELETE, policy, denied);
    denied = check_rename_entry(old_dentry, policy);
    if (denied) return denied;
    if (BPF_CORE_READ(new_dentry, d_inode)) return check_rename_entry(new_dentry, policy);
    return audit_denial(new_dentry, DELETE | WRITE, policy,
                        check_tree(BPF_CORE_READ(new_dentry, d_parent), DELETE | WRITE, policy));
}
SEC("lsm/path_link")
int BPF_PROG(cg_link, struct dentry *old_dentry, const struct path *new_dir, struct dentry *new_dentry, int ret)
{
    if (ret) return ret;
    struct subject policy = current_subject();
    int denied = audited_entry(old_dentry, READ | WRITE | DELETE, policy);
    return denied ? denied : audit_denial(new_dentry, READ | WRITE | DELETE, policy,
                                         check_tree(BPF_CORE_READ(new_dir, dentry), READ | WRITE | DELETE, policy));
}
SEC("lsm/path_symlink")
int BPF_PROG(cg_symlink, const struct path *dir, struct dentry *dentry, const char *old_name, int ret)
{
    if (ret) return ret;
    // 不允许在受保护树中创建绕过对象树匹配的外部符号链接。
    struct subject policy = current_subject();
    return audit_denial(dentry, READ | WRITE | DELETE, policy,
                        check_tree(BPF_CORE_READ(dir, dentry), READ | WRITE | DELETE, policy));
}
SEC("lsm/mmap_file")
int BPF_PROG(cg_mmap, struct file *file, unsigned long reqprot, unsigned long prot, unsigned long flags, int ret)
{
    if (ret || !file) return ret;
    __u32 operation = (prot & (1 | 2 | 4)) ? READ : 0;
    if ((prot & 2) && (flags & 1)) operation |= WRITE; // MAP_SHARED。
    return check_file(file, operation);
}
SEC("lsm/file_mprotect")
int BPF_PROG(cg_mprotect, struct vm_area_struct *vma, unsigned long reqprot, unsigned long prot, int ret)
{
    if (ret) return ret;
    struct file *file = BPF_CORE_READ(vma, vm_file);
    if (!file) return 0;
    __u32 operation = (prot & (1 | 2 | 4)) ? READ : 0;
    if ((prot & 2) && (BPF_CORE_READ(vma, vm_flags) & 8)) operation |= WRITE; // VM_SHARED。
    return check_file(file, operation);
}
char LICENSE[] SEC("license") = "GPL";
