// SPDX-License-Identifier: GPL-2.0
// 从当前进程的实际目录FD核验内核cgroup身份，避免要求跨容器完整cgroupfs挂载。
#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_core_read.h>

struct identity_request {
    __u64 ns_dev;
    __u64 ns_ino;
    __u32 pid;
    __u32 fd;
    __u32 done;
    __u32 level;
    __u64 id;
    __u64 ancestors[4096];
};
struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, 1);
    __type(key, __u32);
    __type(value, struct identity_request);
} identity SEC(".maps");

SEC("raw_tp/sys_enter")
int resolve_current_cgroup_fd(struct bpf_raw_tracepoint_args *ctx)
{
    __u32 zero = 0;
    struct identity_request *request = bpf_map_lookup_elem(&identity, &zero);
    if (!request || request->done) return 0;
    struct bpf_pidns_info info = {};
    if (bpf_get_ns_current_pid_tgid(request->ns_dev, request->ns_ino, &info, sizeof(info))
        || info.tgid != request->pid) return 0;
    struct task_struct *task = (void *)bpf_get_current_task();
    struct files_struct *files = BPF_CORE_READ(task, files);
    struct fdtable *table = BPF_CORE_READ(files, fdt);
    __u32 maximum = BPF_CORE_READ(table, max_fds);
    struct file **fds = BPF_CORE_READ(table, fd);
    struct file *file = NULL;
    struct inode *inode = NULL;
    struct kernfs_node *kn = NULL;
    struct cgroup *cg = NULL;
    request->done = 2;
    if (!files || !table || !fds || request->fd >= maximum || request->fd >= 1048576
        || bpf_probe_read_kernel(&file, sizeof(file), &fds[request->fd]) || !file
        || BPF_CORE_READ_INTO(&inode, file, f_inode) || !inode
        || BPF_CORE_READ_INTO(&kn, inode, i_private) || !kn
        || BPF_CORE_READ_INTO(&cg, kn, priv) || !cg) return 0;
    unsigned int flags = 0;
    if (BPF_CORE_READ_INTO(&flags, cg, self.flags) || !(flags & CSS_ONLINE) || (flags & CSS_DYING)) return 0;
    struct kernfs_node *same = BPF_CORE_READ(cg, kn);
    if (same != kn || BPF_CORE_READ_INTO(&request->id, kn, id)
        || BPF_CORE_READ_INTO(&request->level, cg, level) || request->level >= 4096) return 0;
    __u32 offset = __builtin_preserve_field_info(cg->ancestor_ids, 0);
    __u32 size = (request->level + 1) * sizeof(__u64);
    if (size > sizeof(request->ancestors)) return 0;
    if (bpf_probe_read_kernel(request->ancestors, size, (const char *)cg + offset)) return 0;
    request->done = 1;
    return 0;
}
char LICENSE[] SEC("license") = "GPL";
