// SPDX-License-Identifier: Apache-2.0
#define CGROUP_ID_LEN 64
#define MAX_POD_CHILDREN 64
#define SCOPE_PREFIX "cri-containerd-"
#define SCOPE_SUFFIX ".scope"
#define SCOPE_LEN (CGROUP_ID_LEN + sizeof(SCOPE_PREFIX) + sizeof(SCOPE_SUFFIX) - 2)

// Leave an extra byte so a truncated kernel name cannot match an exact key.
struct owner {
    char pod[80];
    char container[SCOPE_LEN + 2];
};

enum hierarchy { V1_MEMORY = 1, V2_UNIFIED };
enum snapshot_state { SNAPSHOT_UNOBSERVED, SNAPSHOT_COMPLETE, SNAPSHOT_TRUNCATED, SNAPSHOT_INCOMPLETE };
struct observation {
    unsigned long long ns_dev;
    unsigned long long ns_ino;
    unsigned int tid;
    unsigned int state;
    unsigned int hierarchy;
    unsigned int root_level;
    unsigned long long id;
    char target[CGROUP_ID_LEN + 1];
    char scope[SCOPE_LEN + 1];
};

#ifndef __BPF__
// The attached program must always see the same requester identity.
static inline void reset_query(struct observation *out)
{
    __atomic_store_n(&out->state, SNAPSHOT_INCOMPLETE, __ATOMIC_RELAXED);
    out->hierarchy = 0;
    out->root_level = 0;
    out->id = 0;
    __builtin_memset(out->target, 0, sizeof(out->target));
    __builtin_memset(out->scope, 0, sizeof(out->scope));
}
#endif
