// SPDX-License-Identifier: GPL-2.0
// 可信启动器核对实际任务启动身份；不会用普通控制请求中的裸 PID 登记实例。
#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_core_read.h>
struct identity_request { __u64 pidns, start; __u32 kernel_pid, level, local_pid, complete; };
struct { __uint(type, BPF_MAP_TYPE_ARRAY); __uint(max_entries, 1); __type(key, __u32); __type(value, struct identity_request); } identity_request SEC(".maps");
SEC("raw_tp/sys_enter")
int inspect_session_instance(struct bpf_raw_tracepoint_args *ctx)
{
    __u32 zero = 0;
    struct identity_request *request = bpf_map_lookup_elem(&identity_request, &zero);
    if (!request || request->complete || !request->kernel_pid || request->level >= 32) return 0;
    struct task_struct *task = (void *)bpf_get_current_task();
    if (BPF_CORE_READ(task, tgid) != request->kernel_pid) return 0;
    struct task_struct *leader = BPF_CORE_READ(task, group_leader);
    struct pid *pid = leader ? BPF_CORE_READ(leader, thread_pid) : NULL;
    if (!pid || BPF_CORE_READ(pid, level) < request->level) return 0;
    struct upid number = {};
    if (bpf_probe_read_kernel(&number, sizeof(number), &pid->numbers[request->level])) return 0;
    if (!number.ns || BPF_CORE_READ(number.ns, ns.inum) != request->pidns || number.nr <= 0) return 0;
    request->start = BPF_CORE_READ(leader, start_boottime);
    request->local_pid = number.nr;
    request->complete = request->start ? 1 : 0;
    return 0;
}
char LICENSE[] SEC("license") = "GPL";
