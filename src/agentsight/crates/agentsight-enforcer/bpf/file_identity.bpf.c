// SPDX-License-Identifier: GPL-2.0
// 从调用者持有的真实FD读取inode分配代际，避免退出后inode数字复用误匹配。
#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_core_read.h>

struct file_identity { __u32 fd; __u32 generation; __u64 ino; __u32 dev; __u32 error; };
struct file_identity_request { __u64 ns_dev; __u64 ns_ino; __u32 pid; __u32 count; __u32 done; __u32 pad; struct file_identity files[64]; };
struct { __uint(type, BPF_MAP_TYPE_ARRAY); __uint(max_entries, 1); __type(key, __u32); __type(value, struct file_identity_request); } identities SEC(".maps");
SEC("raw_tp/sys_enter")
int capture_file_identities(struct bpf_raw_tracepoint_args *ctx)
{
    __u32 zero = 0;
    struct file_identity_request *request = bpf_map_lookup_elem(&identities, &zero);
    if (!request || request->done || !request->count || request->count > 64) return 0;
    struct bpf_pidns_info info = {};
    if (bpf_get_ns_current_pid_tgid(request->ns_dev, request->ns_ino, &info, sizeof(info)) || info.tgid != request->pid) return 0;
    struct task_struct *task = (void *)bpf_get_current_task();
    struct fdtable *table = BPF_CORE_READ(task, files, fdt);
    struct file **fds = BPF_CORE_READ(table, fd);
    __u32 maximum = BPF_CORE_READ(table, max_fds);
    request->done = 1;
#pragma clang loop unroll(disable)
    for (int i = 0; i < 64; i++) {
        if ((__u32)i >= request->count) break;
        struct file_identity *out = &request->files[i];
        struct file *file = NULL;
        struct inode *inode = NULL;
        if (!table || !fds || out->fd >= maximum || out->fd >= 1048576
            || bpf_probe_read_kernel(&file, sizeof(file), &fds[out->fd]) || !file
            || BPF_CORE_READ_INTO(&inode, file, f_inode) || !inode
            || BPF_CORE_READ_INTO(&out->ino, inode, i_ino)
            || BPF_CORE_READ_INTO(&out->dev, inode, i_sb, s_dev)
            || BPF_CORE_READ_INTO(&out->generation, inode, i_generation)) out->error = 1;
    }
    return 0;
}
char LICENSE[] SEC("license") = "GPL";
