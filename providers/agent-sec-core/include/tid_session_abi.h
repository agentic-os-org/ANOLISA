#ifndef AW_TID_SESSION_ABI_H
#define AW_TID_SESSION_ABI_H

/* ABI v1, native endian. In BPF, include vmlinux.h first. */
#ifndef __BPF__
#include <linux/types.h>
#endif

#define AW_TID_ABI_VERSION 1
#define AW_TID_SLOTS 1024
#define AW_ROLE_HARNESS 0U
#define AW_ROLE_AGENT_TOOL 1U
#define AW_PID_TGID(tgid, tid) (((__u64)(tgid) << 32) | (__u32)(tid))
#define AW_TID_INDEX(tid) ((__u32)(tid) % AW_TID_SLOTS)
#define AW_TID_STATE(session, role) (((__u64)(session) << 32) | (__u32)(role))
#define AW_TID_SESSION(state) ((__u32)((state) >> 32))
#define AW_TID_ROLE(state) ((__u32)(state))

/*
 * ARRAY, BPF_F_MMAPABLE, u32 key, 16-byte value. mmap(offset 0) starts at
 * slot zero. State is one naturally aligned atomic u64. Session zero is
 * reserved for unbound Harness. Nonzero slots resolve to canonical session
 * IDs in the admission registry and must outlive all inherited tasks.
 *
 * A single producer registers exact pid_tgid into tid % AW_TID_SLOTS while
 * state is zero. Collisions must prevent tool entry. The registered thread
 * owns state while it executes; clear state before releasing owner.
 *
 * Consumers single-copy load owner and state, require the exact pid_tgid,
 * and consult inherited task storage first. Missing carrier identity is
 * unbound. The trusted producer uses getpid() and gettid() in its local
 * PID namespace. A consumer using host IDs requires a host-namespace
 * producer. For local IDs, the launcher must bind a separate array to each
 * process instance. The consumer must select that array by process instance
 * and compare IDs in the producer's namespace. Never select by PID alone.
 */
struct aw_tid_entry {
    __u64 owner;
    __u64 state;
};

_Static_assert(sizeof(struct aw_tid_entry) == 16, "AW TID ABI stride");
_Static_assert(__builtin_offsetof(struct aw_tid_entry, state) == 8, "AW TID ABI state");

#endif
