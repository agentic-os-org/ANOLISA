// SPDX-License-Identifier: GPL-2.0
#include "vmlinux_x86.h"
#include <bpf/bpf_core_read.h>
#include <bpf/bpf_helpers.h>
#include "snapshot.h"

// Ubuntu 22.04 ships libbpf 0.5, which provides the CO-RE relocation kind
// but predates the convenience macro added by newer libbpf headers.
#ifndef bpf_core_field_offset
#define bpf_core_field_offset(type, field) \
    __builtin_preserve_field_info(((type *)0)->field, BPF_FIELD_BYTE_OFFSET)
#endif

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 4);
    __type(key, struct owner);
    __type(value, __u32);
} owner SEC(".maps");

// A private FD, never pinned. The reader needs no bpf() calls after mmap.
struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, 1);
    __uint(map_flags, BPF_F_MMAPABLE);
    __type(key, __u32);
    __type(value, struct observation);
} observation SEC(".maps");

// A controller attached to v2 may refer to an ancestor. Use the task's
// actual unified cgroup unless memory is on a distinct legacy hierarchy.
static __always_inline struct cgroup *current_group(struct css_set *groups, __u32 *hierarchy)
{
    struct cgroup *unified = BPF_CORE_READ(groups, dfl_cgrp);
    struct cgroup_root *root = BPF_CORE_READ(unified, root);
    if (!unified || !root)
        return 0;
    if (bpf_core_enum_value_exists(enum cgroup_subsys_id, memory_cgrp_id)) {
        __u32 index = bpf_core_enum_value(enum cgroup_subsys_id, memory_cgrp_id);
        struct cgroup_subsys_state *memory = 0;
        if (index >= 64 || bpf_core_read(&memory, sizeof(memory), &groups->subsys[index]) || !memory)
            return 0;
        struct cgroup *legacy = BPF_CORE_READ(memory, cgroup);
        struct cgroup_root *memory_root = BPF_CORE_READ(legacy, root);
        if (!memory_root)
            return 0;
        if (memory_root != root) {
            *hierarchy = V1_MEMORY;
            return legacy;
        }
    }
    *hierarchy = V2_UNIFIED;
    return unified;
}

SEC("raw_tp/sys_enter")
int snapshot(struct bpf_raw_tracepoint_args *args)
{
    // x86_64 getpgid. The trusted caller issues this synchronously for each query.
    if (args->args[1] != 121)
        return 0;
    __u32 zero = 0;
    struct observation *out = bpf_map_lookup_elem(&observation, &zero);
    if (!out || !out->tid || out->state != SNAPSHOT_UNOBSERVED)
        return 0;
    struct bpf_pidns_info info = {};
    if (bpf_get_ns_current_pid_tgid(out->ns_dev, out->ns_ino, &info, sizeof(info)) ||
        info.pid != out->tid)
        return 0;

    struct task_struct *task = (void *)bpf_get_current_task();
    struct css_set *groups = BPF_CORE_READ(task, cgroups);
    __u32 hierarchy = 0;
    struct cgroup *self = current_group(groups, &hierarchy);
    if (!self)
        return 0;
    struct kernfs_node *own = BPF_CORE_READ(self, kn);
    struct kernfs_node *parent = BPF_CORE_READ(own, parent);
    struct owner tag = {};
    if (!own || !parent ||
        bpf_probe_read_kernel_str(tag.pod, sizeof(tag.pod), BPF_CORE_READ(parent, name)) <= 0 ||
        bpf_probe_read_kernel_str(tag.container, sizeof(tag.container), BPF_CORE_READ(own, name)) <= 0)
        return 0;
    __u32 *systemd = bpf_map_lookup_elem(&owner, &tag);
    if (!systemd)
        return 0;
    struct cgroup_subsys_state *pod = BPF_CORE_READ(self, self.parent);
    if (!pod || BPF_CORE_READ(pod, cgroup, kn) != parent)
        return 0;
    out->state = SNAPSHOT_INCOMPLETE;
    struct list_head *head = (void *)((char *)pod + bpf_core_field_offset(struct cgroup_subsys_state, children));
    struct list_head *cursor = BPF_CORE_READ(head, next);
    __u64 found = 0;
    int level = 0;
    for (int i = 0; i < MAX_POD_CHILDREN && cursor && cursor != head; i++) {
        struct cgroup_subsys_state *child = (void *)((char *)cursor - bpf_core_field_offset(struct cgroup_subsys_state, sibling));
        cursor = BPF_CORE_READ(cursor, next);
        struct cgroup *group = BPF_CORE_READ(child, cgroup);
        struct kernfs_node *node = BPF_CORE_READ(group, kn);
        if (!node || BPF_CORE_READ(child, parent) != pod || BPF_CORE_READ(node, parent) != parent)
            return 0;
        char leaf[SCOPE_LEN + 2] = {};
        int len = bpf_probe_read_kernel_str(leaf, sizeof(leaf), BPF_CORE_READ(node, name));
        if (len <= 0)
            return 0;
        if (*systemd) {
            if (len != SCOPE_LEN + 1 || __builtin_memcmp(leaf, out->scope, SCOPE_LEN))
                continue;
        } else if (len != CGROUP_ID_LEN + 1 || __builtin_memcmp(leaf, out->target, CGROUP_ID_LEN))
            continue;
        if (found || bpf_core_read(&found, sizeof(found), &node->id) || found <= 1 ||
            bpf_core_read(&level, sizeof(level), &group->level) || level <= 0 || level >= 4096)
            return 0;
    }
    if (cursor == head) {
        out->id = found;
        out->root_level = level;
        out->hierarchy = hierarchy;
        out->state = SNAPSHOT_COMPLETE;
    } else if (cursor) {
        out->state = SNAPSHOT_TRUNCATED;
    }
    return 0;
}
char LICENSE[] SEC("license") = "GPL";
