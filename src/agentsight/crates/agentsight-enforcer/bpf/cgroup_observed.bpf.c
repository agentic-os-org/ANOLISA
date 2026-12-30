// SPDX-License-Identifier: GPL-2.0
#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_core_read.h>
#include <bpf/bpf_tracing.h>

#define NAME_BYTES 65
#define MAX_SIBLINGS 64
#define MAX_DEPTH 4096

struct query {
    __u64 ns_dev, ns_ino;
    __u32 tid, state;
    char pod[40], container[NAME_BYTES];
    __u64 serial, id;
    __u32 level;
    __u64 ancestors[MAX_DEPTH];
};
struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, 1);
    __type(key, __u32);
    __type(value, struct query);
} observed SEC(".maps");

static __always_inline int online(struct cgroup *cg)
{
    unsigned int flags;
    return cg && !BPF_CORE_READ_INTO(&flags, cg, self.flags) &&
           (flags & CSS_ONLINE) && !(flags & CSS_DYING);
}

static __always_inline int container_name(const char *name)
{
    for (int i = 0; i < NAME_BYTES - 1; i++) {
        char ch = name[i];
        if ((ch < '0' || ch > '9') && (ch < 'a' || ch > 'f')) return 0;
    }
    return !name[NAME_BYTES - 1];
}

SEC("raw_tp/sys_enter")
int observe_sibling(struct bpf_raw_tracepoint_args *ctx)
{
    __u32 zero = 0;
    struct query *out = bpf_map_lookup_elem(&observed, &zero);
    if (!out || !out->tid || out->state) return 0;
    struct bpf_pidns_info info = {};
    if (bpf_get_ns_current_pid_tgid(out->ns_dev, out->ns_ino, &info, sizeof(info)) ||
        info.pid != out->tid) return 0;
    out->state = 2;
    struct task_struct *task = (void *)bpf_get_current_task();
    struct css_set *groups = BPF_CORE_READ(task, cgroups);
    unsigned int index = bpf_core_enum_value(enum cgroup_subsys_id, memory_cgrp_id);
    struct cgroup_subsys_state *own_css;
    if (!groups || index >= CGROUP_SUBSYS_COUNT ||
        bpf_probe_read_kernel(&own_css, sizeof(own_css), &groups->subsys[index]) || !own_css) return 0;
    struct cgroup *own = BPF_CORE_READ(own_css, cgroup);
    struct cgroup_subsys_state *pod_css = BPF_CORE_READ(own_css, parent);
    struct cgroup *pod = BPF_CORE_READ(pod_css, cgroup);
    if (!online(own) || !online(pod)) return 0;
    struct cgroup_root *root = BPF_CORE_READ(own, root);
    int hierarchy = 0;
    if (!root || BPF_CORE_READ_INTO(&hierarchy, root, hierarchy_id) || hierarchy <= 0 ||
        BPF_CORE_READ(pod, root) != root) return 0;
    struct kernfs_node *own_node = BPF_CORE_READ(own, kn);
    struct kernfs_node *pod_node = BPF_CORE_READ(pod, kn);
    if (!own_node || !pod_node || BPF_CORE_READ(own_node, parent) != pod_node) return 0;
    char leaf[NAME_BYTES + 1] = {};
    if (bpf_probe_read_kernel_str(leaf, sizeof(leaf), BPF_CORE_READ(own_node, name)) != NAME_BYTES ||
        !container_name(leaf)) return 0;
    char parent[41] = {};
    if (bpf_probe_read_kernel_str(parent, sizeof(parent), BPF_CORE_READ(pod_node, name)) != sizeof(out->pod)) return 0;
    for (int i = 0; i < sizeof(out->pod); i++) if (parent[i] != out->pod[i]) return 0;

    // CSS children are RCU-linked; reject inconsistent, ambiguous or incomplete walks.
    struct list_head *head = __builtin_preserve_access_index(&pod_css->children);
    struct list_head *cursor = BPF_CORE_READ(head, next);
    struct cgroup *match = NULL;
    struct kernfs_node *node_match = NULL;
    unsigned int sibling = __builtin_preserve_field_info(own_css->sibling, 0);
    for (int i = 0; i < MAX_SIBLINGS && cursor && cursor != head; i++) {
        struct cgroup_subsys_state *child = (void *)((char *)cursor - sibling);
        cursor = BPF_CORE_READ(cursor, next);
        struct cgroup *cg = BPF_CORE_READ(child, cgroup);
        struct kernfs_node *node = BPF_CORE_READ(cg, kn);
        if (!cg || !node || BPF_CORE_READ(child, parent) != pod_css || BPF_CORE_READ(node, parent) != pod_node) return 0;
        if (cg == own || !online(cg)) continue;
        int len = bpf_probe_read_kernel_str(leaf, sizeof(leaf), BPF_CORE_READ(node, name));
        if (len <= 0) return 0;
        if (len != NAME_BYTES) continue;
        int equal = 1;
        for (int j = 0; j < NAME_BYTES; j++) if (leaf[j] != out->container[j]) { equal = 0; break; }
        if (!equal) continue;
        if (match) return 0;
        match = cg;
        node_match = node;
    }
    if (cursor != head) return 0;
    if (!match) { out->state = 3; return 0; }
    __u64 serial = BPF_CORE_READ(match, self.serial_nr);
    __u32 level;
    if (!serial || BPF_CORE_READ_INTO(&level, match, level) || !level || level >= MAX_DEPTH ||
        BPF_CORE_READ_INTO(&out->id, node_match, id) || !out->id) return 0;
    __u32 offset = __builtin_preserve_field_info(match->ancestor_ids, 0);
    // Keep the bound in the full register for older BPF verifiers.
    __u64 depth = level;
    asm volatile("" : "+r"(depth));
    __u64 size = ((depth & (MAX_DEPTH - 1)) + 1) * sizeof(__u64);
    if (bpf_probe_read_kernel(out->ancestors, size, (const char *)match + offset)) return 0;
    if (!online(match) || BPF_CORE_READ(match, self.serial_nr) != serial ||
        BPF_CORE_READ(match, kn) != node_match || BPF_CORE_READ(node_match, parent) != pod_node ||
        BPF_CORE_READ(node_match, id) != out->id) return 0;
    out->serial = serial;
    out->level = level;
    out->state = 1;
    return 0;
}

SEC("lsm/file_open")
int BPF_PROG(confirm_file_open, struct file *file, int ret)
{
    __u32 zero = 0;
    struct query *out = bpf_map_lookup_elem(&observed, &zero);
    struct bpf_pidns_info info = {};
    if (!ret && out && out->tid &&
        !bpf_get_ns_current_pid_tgid(out->ns_dev, out->ns_ino, &info, sizeof(info)) &&
        info.pid == out->tid) out->state = 1;
    return ret;
}

char LICENSE[] SEC("license") = "GPL";
