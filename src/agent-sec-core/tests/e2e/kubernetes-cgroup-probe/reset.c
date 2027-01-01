// SPDX-License-Identifier: Apache-2.0
#include <stdio.h>
#include <string.h>
#include "snapshot.h"

#define CHECK(cond) do { \
    if (!(cond)) { \
        fprintf(stderr, "check failed at %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

int main(void)
{
    struct observation slot = { .ns_dev = 17, .ns_ino = 0x100000001ULL, .tid = 23 };
    for (int i = 0; i < 3; ++i) {
        slot.state = SNAPSHOT_COMPLETE;
        slot.hierarchy = V2_UNIFIED;
        slot.root_level = 2;
        slot.id = 42;
        memset(slot.target, 'a', sizeof(slot.target));
        memset(slot.scope, 'b', sizeof(slot.scope));
        reset_query(&slot);
        CHECK(slot.ns_dev == 17 && slot.ns_ino == 0x100000001ULL && slot.tid == 23);
        CHECK(slot.state == SNAPSHOT_INCOMPLETE);
        CHECK(!slot.hierarchy && !slot.root_level && !slot.id);
        CHECK(!memcmp(slot.target, (char[sizeof(slot.target)]){0}, sizeof(slot.target)));
        CHECK(!memcmp(slot.scope, (char[sizeof(slot.scope)]){0}, sizeof(slot.scope)));
    }
}
