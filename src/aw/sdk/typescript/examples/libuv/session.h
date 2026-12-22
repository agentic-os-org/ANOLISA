/* One launcher, one process and one private v3 identity table per attachment. */
#ifndef AW_UV_SESSION_H
#define AW_UV_SESSION_H

#include <linux/types.h>

struct aw_uv_row {
    __u64 sequence;
    __u64 owner;
    __u64 digest[4];
    __u32 role;
    __u32 state;
    __u64 reserved;
};

_Static_assert(sizeof(struct aw_uv_row) == 64, "Unexpected v3 table layout");

struct aw_uv_status {
    __u64 device;
    __u64 inode;
    __u32 tgid;
    __u32 errors;
    __u64 submitted;
    __u64 entered;
    __u64 cleared;
    __u64 cancelled;
};

#endif
