// Experimental Linux x86-64 profile for the file pool in libuv 1.51.
#include <linux/bpf.h>
#include <asm/ptrace.h>
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_tracing.h>
#include "session.h"

struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, 1024);
    __uint(map_flags, BPF_F_MMAPABLE);
    __type(key, __u32);
    __type(value, struct aw_uv_row);
} rows SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, 1);
    __type(key, __u32);
    __type(value, struct aw_uv_status);
} status SEC(".maps");

struct identity {
    __u64 digest[4];
};

// The work pointer is unique only between submission and completion in one process.
struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 4096);
    __type(key, __u64);
    __type(value, struct identity);
} pending SEC(".maps");

struct frame {
    __u64 sequence;
    __u32 depth;
};

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 1024);
    __type(key, __u32);
    __type(value, struct frame);
} running SEC(".maps");

#define COUNT(field) __sync_fetch_and_add(&s->field, 1)

static __always_inline struct aw_uv_status *current(__u64 *owner) {
    __u32 key = 0;
    struct aw_uv_status *s = bpf_map_lookup_elem(&status, &key);
    if (!s || !s->tgid || bpf_get_current_pid_tgid() >> 32 != s->tgid)
        return 0;
    struct bpf_pidns_info local = {};
    if (bpf_get_ns_current_pid_tgid(s->device, s->inode, &local, sizeof(local))) {
        COUNT(errors);
        return 0;
    }
    *owner = ((__u64)local.tgid << 32) | local.pid;
    return s;
}

static __always_inline struct aw_uv_row *slot(__u32 tid) {
    __u32 index = tid % 1024;
    return bpf_map_lookup_elem(&rows, &index);
}

SEC("uprobe")
int submit(struct pt_regs *ctx) {
    // UV__WORK_FAST_IO. This profile assumes the verified build's argument order.
    if (PT_REGS_PARM3(ctx) != 1)
        return 0;
    __u64 owner, key = PT_REGS_PARM2(ctx);
    struct aw_uv_status *s = current(&owner);
    if (!s)
        return 0;
    // Never reuse a stale snapshot, including on an unmarked submission.
    if (bpf_map_delete_elem(&pending, &key) == 0)
        COUNT(errors);
    volatile struct aw_uv_row *row = slot(owner);
    if (!row || row->owner != owner)
        return 0;
    __u64 seq = row->sequence;
    if (!seq || (seq & 1) || row->role != 1 || row->state != 1 || row->reserved) {
        COUNT(errors);
        return 0;
    }
    struct identity copy;
    for (int i = 0; i < 4; i++)
        copy.digest[i] = row->digest[i];
    if (row->sequence != seq || row->owner != owner ||
        bpf_map_update_elem(&pending, &key, &copy, BPF_NOEXIST))
        COUNT(errors);
    else
        COUNT(submitted);
    return 0;
}

SEC("uprobe")
int enter_file(struct pt_regs *ctx) {
    __u64 owner, key = PT_REGS_PARM1(ctx);
    struct aw_uv_status *s = current(&owner);
    if (!s)
        return 0;
    __u32 tid = owner;
    struct frame *outer = bpf_map_lookup_elem(&running, &tid);
    if (outer) {
        // A nested synchronous file call must not clear its caller's slot.
        outer->depth++;
        return 0;
    }
    struct identity *snapshot = bpf_map_lookup_elem(&pending, &key);
    if (!snapshot)
        return 0;
    struct identity copy = *snapshot;
    if (bpf_map_delete_elem(&pending, &key)) {
        COUNT(errors);
        return 0;
    }
    struct aw_uv_row *row = slot(tid);
    if (!row || __sync_val_compare_and_swap(&row->owner, 0, owner)) {
        COUNT(errors);
        return 0;
    }
    struct frame frame = { .sequence = row->sequence + 2 };
    if (row->state || row->role || row->reserved || (row->sequence & 1) ||
        row->sequence > ~0ULL - 4 ||
        bpf_map_update_elem(&running, &tid, &frame, BPF_NOEXIST)) {
        __sync_val_compare_and_swap(&row->owner, owner, 0);
        COUNT(errors);
        return 0;
    }
    __sync_fetch_and_add(&row->sequence, 1);
    __builtin_memcpy(row->digest, copy.digest, sizeof(copy.digest));
    row->role = 1;
    row->state = 1;
    __sync_fetch_and_add(&row->sequence, 1);
    COUNT(entered);
    return 0;
}

SEC("uretprobe")
int leave_file(struct pt_regs *ctx) {
    __u64 owner;
    struct aw_uv_status *s = current(&owner);
    if (!s)
        return 0;
    __u32 tid = owner;
    struct frame *frame = bpf_map_lookup_elem(&running, &tid);
    if (!frame)
        return 0;
    if (frame->depth) {
        frame->depth--;
        return 0;
    }
    struct aw_uv_row *row = slot(tid);
    if (!row || row->owner != owner || row->sequence != frame->sequence) {
        COUNT(errors);
    } else {
        __sync_fetch_and_add(&row->sequence, 1);
        __builtin_memset(row->digest, 0, sizeof(row->digest));
        row->state = row->role = 0;
        __sync_fetch_and_add(&row->sequence, 1);
        __sync_val_compare_and_swap(&row->owner, owner, 0);
        COUNT(cleared);
    }
    bpf_map_delete_elem(&running, &tid);
    return 0;
}

SEC("uprobe")
int complete(struct pt_regs *ctx) {
    __u64 owner, key = PT_REGS_PARM1(ctx);
    struct aw_uv_status *s = current(&owner);
    if (s && !bpf_map_delete_elem(&pending, &key)) {
        if ((int)PT_REGS_PARM2(ctx) == -125) // UV_ECANCELED on Linux.
            COUNT(cancelled);
        else
            COUNT(errors);
    }
    return 0;
}

char LICENSE[] SEC("license") = "GPL";
