// SPDX-License-Identifier: (LGPL-2.1 OR BSD-2-Clause)
// A short, PID-scoped diagnostic. No write buffers or per-write ring events.
#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_core_read.h>
#include <bpf/bpf_tracing.h>

char LICENSE[] SEC("license") = "Dual BSD/GPL";

struct settings {
    u64 pid, ns_dev, ns_ino, drops;
};

struct identity {
    u64 dev, ino;
};

struct pending {
    struct identity id;
    u64 empty;
};

struct totals {
    u64 bytes, calls, empty_starts;
    char name[96];
    char parents[4][64];
};

// One .bss per diagnostic. Unrelated tasks can return without a map lookup.
struct settings target;

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 256);
    __type(key, u64);
    __type(value, struct pending);
} outstanding SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 256);
    __type(key, struct identity);
    __type(value, struct totals);
} files SEC(".maps");

static __always_inline bool selected(u64 tid)
{
    if (!target.ns_ino)
        return (tid >> 32) == target.pid;
    struct bpf_pidns_info ns = {};
    return !bpf_get_ns_current_pid_tgid(target.ns_dev, target.ns_ino, &ns, sizeof(ns)) &&
           ns.tgid == target.pid;
}

static __always_inline int begin(struct file *file, loff_t *offset)
{
    u64 tid = bpf_get_current_pid_tgid();
    if (!selected(tid))
        return 0;
    // A missed return must not attribute the next non-file write to a stale inode.
    if (bpf_map_lookup_elem(&outstanding, &tid)) {
        bpf_map_delete_elem(&outstanding, &tid);
        __sync_fetch_and_add(&target.drops, 1);
    }
    struct inode *inode = BPF_CORE_READ(file, f_inode);
    if ((BPF_CORE_READ(inode, i_mode) & 0170000) != 0100000)
        return 0;
    struct pending p = {};
    p.id.dev = BPF_CORE_READ(inode, i_sb, s_dev);
    p.id.ino = BPF_CORE_READ(inode, i_ino);
    if (!p.id.ino)
        return 0;
    loff_t size, pos;
    if (!BPF_CORE_READ_INTO(&size, inode, i_size) && !size &&
        !bpf_probe_read_kernel(&pos, sizeof(pos), offset) && !pos)
        p.empty = 1;
    if (!bpf_map_lookup_elem(&files, &p.id)) {
        struct totals fresh = {};
        struct dentry *d = BPF_CORE_READ(file, f_path.dentry);
        const unsigned char *name = BPF_CORE_READ(d, d_name.name);
        bpf_probe_read_kernel_str(fresh.name, sizeof(fresh.name), name);
        // Dentries stop at the filesystem root. Never infer a mount point.
#pragma unroll
        for (int i = 0; i < 4; i++) {
            struct dentry *parent = BPF_CORE_READ(d, d_parent);
            if (!parent || parent == d || parent == BPF_CORE_READ(parent, d_parent))
                break;
            name = BPF_CORE_READ(parent, d_name.name);
            if (bpf_probe_read_kernel_str(fresh.parents[i], sizeof(fresh.parents[i]), name) <= 1)
                break;
            d = parent;
        }
        bpf_map_update_elem(&files, &p.id, &fresh, BPF_NOEXIST);
    }
    if (bpf_map_update_elem(&outstanding, &tid, &p, BPF_ANY))
        __sync_fetch_and_add(&target.drops, 1);
    return 0;
}

static __always_inline int finish(long completed)
{
    u64 tid = bpf_get_current_pid_tgid();
    if (!selected(tid))
        return 0;
    struct pending *p = bpf_map_lookup_elem(&outstanding, &tid);
    if (!p)
        return 0;
    if (completed > 0) {
        struct totals *sum = bpf_map_lookup_elem(&files, &p->id);
        if (sum) {
            __sync_fetch_and_add(&sum->bytes, completed);
            __sync_fetch_and_add(&sum->calls, 1);
            if (p->empty)
                __sync_fetch_and_add(&sum->empty_starts, 1);
        } else {
            __sync_fetch_and_add(&target.drops, 1);
        }
    }
    bpf_map_delete_elem(&outstanding, &tid);
    return 0;
}

// Keep both entry and return accounting. A failed or short write must never
// count the requested length, and the old inode size is only known at entry.
SEC("fentry/vfs_write")
int BPF_PROG(hot_enter, struct file *file, const char *buf, size_t count, loff_t *pos)
{
    return begin(file, pos);
}

SEC("fexit/vfs_write")
int BPF_PROG(hot_exit, struct file *file, const char *buf, size_t count, loff_t *pos, long ret)
{
    return finish(ret);
}

SEC("fentry/vfs_writev")
int BPF_PROG(hot_enterv, struct file *file, const struct iovec *vec, unsigned long count, loff_t *pos)
{
    return begin(file, pos);
}

SEC("fexit/vfs_writev")
int BPF_PROG(hot_exitv, struct file *file, const struct iovec *vec, unsigned long count,
             loff_t *pos, int flags, long ret)
{
    return finish(ret);
}

// Both VFS calls pass file and position as arguments 1 and 4.
SEC("kprobe")
int begin_write(struct pt_regs *ctx)
{
    return begin((struct file *)PT_REGS_PARM1(ctx), (loff_t *)PT_REGS_PARM4(ctx));
}

SEC("kretprobe")
int end_write(struct pt_regs *ctx)
{
    return finish(PT_REGS_RC(ctx));
}
