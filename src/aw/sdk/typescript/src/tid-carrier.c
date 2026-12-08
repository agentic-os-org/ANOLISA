/* Linux AW TID ABI v1. Keep the entire publication inside one native call. */
#define _GNU_SOURCE
#include <fcntl.h>
#include <limits.h>
#include <linux/bpf.h>
#include <node_api.h>
#include <stdint.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>

#include "tid_session_abi.h"

#define MAP_SIZE (AW_TID_SLOTS * sizeof(struct aw_tid_entry))
_Static_assert(__atomic_always_lock_free(8, 0), "AW requires lock-free 64-bit atomics");
_Static_assert(AW_TID_ABI_VERSION == 1, "unsupported AW TID ABI");

static napi_value fail(napi_env env, const char *code) {
    napi_throw_error(env, code, code);
    return NULL;
}

static int open_map(const char *path, bool pinned) {
    if (!pinned)
        return open(path, O_RDWR | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC);
    union bpf_attr attr = {.pathname = (uintptr_t)path};
    return syscall(SYS_bpf, BPF_OBJ_GET, &attr, sizeof(attr));
}

static bool valid_map(int fd, bool pinned) {
    if (!pinned) {
        struct stat info;
        return fstat(fd, &info) == 0 && S_ISREG(info.st_mode) &&
               (info.st_mode & 07777) == 0600 && info.st_uid == geteuid() &&
               info.st_size == MAP_SIZE;
    }
    struct bpf_map_info info = {0};
    union bpf_attr attr = {
        .info = {.bpf_fd = fd, .info_len = sizeof(info), .info = (uintptr_t)&info}
    };
    return syscall(SYS_bpf, BPF_OBJ_GET_INFO_BY_FD, &attr, sizeof(attr)) == 0 &&
           info.type == BPF_MAP_TYPE_ARRAY && info.key_size == sizeof(uint32_t) &&
           info.value_size == sizeof(struct aw_tid_entry) &&
           info.max_entries == AW_TID_SLOTS && (info.map_flags & BPF_F_MMAPABLE);
}

static napi_value run(napi_env env, napi_callback_info call) {
    size_t argc = 4, len;
    napi_value args[4], receiver, result;
    napi_valuetype type;
    char path[PATH_MAX];
    bool pinned;
    uint32_t slot;
    if (napi_get_cb_info(env, call, &argc, args, NULL, NULL) != napi_ok || argc != 4 ||
        napi_get_value_string_utf8(env, args[0], NULL, 0, &len) != napi_ok ||
        len >= sizeof(path) ||
        napi_get_value_string_utf8(env, args[0], path, sizeof(path), &len) != napi_ok ||
        path[0] != '/' || strlen(path) != len ||
        napi_get_value_bool(env, args[1], &pinned) != napi_ok ||
        napi_get_value_uint32(env, args[2], &slot) != napi_ok || slot == 0 ||
        napi_typeof(env, args[3], &type) != napi_ok || type != napi_function ||
        napi_get_undefined(env, &receiver) != napi_ok)
        return fail(env, "tid_carrier_invalid_call");

    int fd = open_map(path, pinned);
    if (fd < 0)
        return fail(env, "tid_carrier_map_unavailable");
    struct aw_tid_entry *entries = MAP_FAILED;
    if (valid_map(fd, pinned))
        entries = mmap(NULL, MAP_SIZE, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    if (entries == MAP_FAILED)
        return fail(env, "tid_carrier_invalid_map");
    if (madvise(entries, MAP_SIZE, MADV_DONTFORK)) {
        munmap(entries, MAP_SIZE);
        return fail(env, "tid_carrier_invalid_map");
    }

    pid_t tid = syscall(SYS_gettid);
    struct aw_tid_entry *entry = &entries[AW_TID_INDEX(tid)];
    __u64 expected = 0;
    if (__atomic_load_n(&entry->state, __ATOMIC_ACQUIRE) ||
        !__atomic_compare_exchange_n(&entry->owner, &expected, AW_PID_TGID(getpid(), tid),
                                     false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
        munmap(entries, MAP_SIZE);
        return fail(env, "tid_carrier_slot_collision");
    }
    __atomic_store_n(&entry->state, AW_TID_STATE(slot, AW_ROLE_AGENT_TOOL), __ATOMIC_RELEASE);
    napi_status status = napi_call_function(env, receiver, args[3], 0, NULL, &result);
    __atomic_store_n(&entry->state, 0, __ATOMIC_RELEASE);
    __atomic_store_n(&entry->owner, 0, __ATOMIC_RELEASE);
    munmap(entries, MAP_SIZE);
    if (status == napi_pending_exception)
        return NULL;
    return status == napi_ok ? result : fail(env, "tid_carrier_callback_failed");
}

NAPI_MODULE_INIT() {
    (void)exports;
    napi_value fn;
    if (napi_create_function(env, "run", NAPI_AUTO_LENGTH, run, NULL, &fn) != napi_ok)
        return NULL;
    return fn;
}
