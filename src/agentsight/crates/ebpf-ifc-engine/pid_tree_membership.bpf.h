// SPDX-License-Identifier: GPL-2.0 OR BSD-3-Clause
#ifndef ACTPLANE_PID_TREE_MEMBERSHIP_BPF_H
#define ACTPLANE_PID_TREE_MEMBERSHIP_BPF_H

#define PID_TREE_MEMBERS_MAX 16384

struct pid_tree_process {
	__u64 start_boottime;
	__u32 tgid;
	__u32 reserved;
};

struct {
	__uint(type, BPF_MAP_TYPE_HASH);
	__uint(max_entries, PID_TREE_MEMBERS_MAX);
	__type(key, struct pid_tree_process);
	__type(value, __u64);
} te_pid_members SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_HASH);
	__uint(max_entries, 8);
	__type(key, __u64);
	__type(value, __u64);
} te_pid_tree_loss SEC(".maps");

static __always_inline int pid_tree_leader_identity(
	struct task_struct *leader, struct pid_tree_process *key)
{
	if (!leader || BPF_CORE_READ(leader, pid) != BPF_CORE_READ(leader, tgid))
		return 0;
	key->tgid = BPF_CORE_READ(leader, tgid);
	key->start_boottime = BPF_CORE_READ(leader, start_boottime);
	return key->tgid && key->start_boottime;
}

SEC("raw_tp/sched_process_fork")
int pid_tree_fork(__u64 *ctx)
{
	struct task_struct *parent = (void *)ctx[0];
	struct task_struct *child = (void *)ctx[1];
	struct pid_tree_process parent_key = {}, child_key = {};
	__u64 *tree;

	if (!pid_tree_leader_identity(child, &child_key))
		return 0;
	if (!pid_tree_leader_identity(BPF_CORE_READ(parent, group_leader), &parent_key))
		return 0;
	tree = bpf_map_lookup_elem(&te_pid_members, &parent_key);
	if (tree) {
		__u64 tree_id = *tree;
		if (bpf_map_update_elem(&te_pid_members, &child_key, &tree_id, BPF_NOEXIST)) {
			__u64 *owner = bpf_map_lookup_elem(&te_pid_members, &child_key);
			if (!owner || *owner != tree_id) {
				__u64 *lost = bpf_map_lookup_elem(&te_pid_tree_loss, &tree_id);
				if (lost)
					__sync_fetch_and_add(lost, 1);
			}
		}
	}
	return 0;
}

SEC("raw_tp/sched_process_free")
int pid_tree_free(__u64 *ctx)
{
	struct task_struct *task = (void *)ctx[0];
	struct pid_tree_process key = {};

	/* 在线程组首线程退出但其他线程仍存活时，不能撤销进程归属。 */
	if (task == BPF_CORE_READ(task, group_leader) && pid_tree_leader_identity(task, &key))
		bpf_map_delete_elem(&te_pid_members, &key);
	return 0;
}

#ifdef ACTPLANE_PID_TREE_ALLOC_PROBE
struct {
	__uint(type, BPF_MAP_TYPE_TASK_STORAGE);
	__uint(map_flags, BPF_F_NO_PREALLOC);
	__type(key, int);
	__type(value, __u64);
} te_pid_reserved SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_HASH);
	__uint(max_entries, 8);
	__type(key, __u64);
	__type(value, __u32);
} te_pid_tree_active SEC(".maps");

static __noinline __u32 pid_tree_active_domain(void)
{
	struct task_struct *task = bpf_get_current_task_btf();
	struct pid_tree_process key = {};
	__u64 *tree = NULL;
	__u64 tree_id;
	__u32 *domain;

	if (pid_tree_leader_identity(BPF_CORE_READ(task, group_leader), &key))
		tree = bpf_map_lookup_elem(&te_pid_members, &key);
	if (!tree)
		tree = bpf_task_storage_get(&te_pid_reserved, task, NULL, 0);
	if (!tree)
		return 0;
	tree_id = *tree;
	domain = bpf_map_lookup_elem(&te_pid_tree_active, &tree_id);
	return domain ? *domain : 0;
}

SEC("lsm/task_alloc")
int BPF_PROG(pid_tree_reserve, struct task_struct *child,
	     unsigned long clone_flags, int ret)
{
	struct task_struct *parent = bpf_get_current_task_btf();
	struct pid_tree_process key = {};
	__u64 *tree = NULL, tree_id;

	if (ret)
		return ret;
	if (pid_tree_leader_identity(BPF_CORE_READ(parent, group_leader), &key))
		tree = bpf_map_lookup_elem(&te_pid_members, &key);
	if (!tree)
		tree = bpf_task_storage_get(&te_pid_reserved, parent, NULL, 0);
	if (!tree)
		return 0;
	tree_id = *tree;
	if (!bpf_task_storage_get(&te_pid_reserved, child, &tree_id,
				  BPF_LOCAL_STORAGE_GET_F_CREATE))
		return -12; /* ENOMEM */
	return 0;
}
#endif

#endif
