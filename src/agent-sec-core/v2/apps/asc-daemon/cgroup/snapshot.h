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
    char target[CGROUP_ID_LEN + 1];
    char scope[SCOPE_LEN + 1];
    unsigned int state;
    unsigned int hierarchy;
    unsigned int root_level;
    unsigned long long id;
};
