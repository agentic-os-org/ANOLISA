/* Keep each Linux thread marker publication inside one native call. */
#define _GNU_SOURCE
#include <fcntl.h>
#include <limits.h>
#include <linux/bpf.h>
#include <node_api.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>

#include "tid_session_abi.h"

/* Direct identity layout. The reader checks the sequence before and after
 * copying owner and payload. Odd or changed sequences are never admissible. */
struct session_entry {
    uint64_t owner;
    uint64_t sequence;
    unsigned char identity[256 + 512 + 240];
};
_Static_assert(sizeof(struct session_entry) == 1024, "AW direct identity stride");
_Static_assert(__atomic_always_lock_free(8, 0), "AW requires lock-free 64-bit atomics");
_Static_assert(AW_TID_ABI_VERSION == 1, "unsupported AW TID ABI");

struct carrier {
    void *entries;
    size_t size;
    pid_t pid;
    int fixture_fd;
    bool active;
};

static napi_value fail(napi_env env, const char *code) {
    napi_throw_error(env, code, code);
    return NULL;
}

static bool valid_fixture(int fd, size_t size) {
    struct stat info;
    return fstat(fd, &info) == 0 && S_ISREG(info.st_mode) &&
           (info.st_mode & 07777) == 0600 && info.st_uid == geteuid() &&
           info.st_size == (off_t)size;
}

/* A delegated worker can have mmap permission without access to bpf(2). */
static bool read_fdinfo(int fd, struct bpf_map_info *info) {
    char path[64], line[128];
    snprintf(path, sizeof(path), "/proc/self/fdinfo/%d", fd);
    FILE *file = fopen(path, "re");
    if (!file)
        return false;
    while (fgets(line, sizeof(line), file)) {
        sscanf(line, "map_type: %u", &info->type);
        sscanf(line, "key_size: %u", &info->key_size);
        sscanf(line, "value_size: %u", &info->value_size);
        sscanf(line, "max_entries: %u", &info->max_entries);
        sscanf(line, "map_flags: %x", &info->map_flags);
    }
    bool ok = !ferror(file);
    fclose(file);
    return ok;
}

static bool valid_map(int fd, size_t stride) {
    struct bpf_map_info info = {0};
    union bpf_attr attr = {
        .info = {.bpf_fd = fd, .info_len = sizeof(info), .info = (uintptr_t)&info}
    };
    if (!read_fdinfo(fd, &info) &&
        syscall(SYS_bpf, BPF_OBJ_GET_INFO_BY_FD, &attr, sizeof(attr)) < 0)
        return false;
    return info.type == BPF_MAP_TYPE_ARRAY && info.key_size == sizeof(uint32_t) &&
           info.value_size == stride &&
           info.max_entries == AW_TID_SLOTS && (info.map_flags & BPF_F_MMAPABLE);
}

static void release(struct carrier *carrier) {
    if (carrier->entries != MAP_FAILED && carrier->pid == getpid())
        munmap(carrier->entries, carrier->size);
    carrier->entries = MAP_FAILED;
    if (carrier->fixture_fd >= 0)
        close(carrier->fixture_fd);
    carrier->fixture_fd = -1;
}

static void finalize(napi_env env, void *data, void *hint) {
    (void)env;
    (void)hint;
    release(data);
    free(data);
}

static napi_value publish(napi_env env, struct carrier *carrier, napi_value value) {
    void *bytes = NULL;
    size_t length;
    napi_valuetype type;
    pid_t tid = syscall(SYS_gettid);
    struct session_entry *entry = (struct session_entry *)carrier->entries + AW_TID_INDEX(tid);
    if (napi_typeof(env, value, &type) != napi_ok ||
        (type != napi_null && (napi_get_buffer_info(env, value, &bytes, &length) != napi_ok ||
                               length != sizeof(entry->identity))))
        return fail(env, "tid_carrier_invalid_call");
    uint64_t expected = 0;
    if (!carrier->active && (!bytes || !__atomic_compare_exchange_n(
            &entry->owner, &expected, AW_PID_TGID(carrier->pid, tid), false,
            __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)))
        return fail(env, "tid_carrier_slot_collision");

    __atomic_fetch_add(&entry->sequence, 1, __ATOMIC_ACQ_REL);
    if (bytes)
        memcpy(entry->identity, bytes, sizeof(entry->identity));
    else
        memset(entry->identity, 0, sizeof(entry->identity));
    __atomic_fetch_add(&entry->sequence, 1, __ATOMIC_RELEASE);
    carrier->active = bytes != NULL;
    if (!bytes)
        __atomic_store_n(&entry->owner, 0, __ATOMIC_RELEASE);
    napi_value result;
    napi_get_boolean(env, true, &result);
    return result;
}

/* The private native closure owns one mapping. A zero-argument call closes it. */
static napi_value run(napi_env env, napi_callback_info call) {
    size_t argc = 2;
    napi_value args[2], receiver, result;
    napi_valuetype type;
    uint32_t slot;
    void *data;
    if (napi_get_cb_info(env, call, &argc, args, NULL, &data) != napi_ok ||
        napi_get_undefined(env, &receiver) != napi_ok)
        return fail(env, "tid_carrier_invalid_call");
    struct carrier *carrier = data;
    if (carrier->pid != getpid())
        return fail(env, "tid_carrier_forked");
    if (argc == 0) {
        if (carrier->active)
            return fail(env, "tid_carrier_busy");
        release(carrier);
        return receiver;
    }
    if (carrier->entries == MAP_FAILED)
        return fail(env, "tid_carrier_closed");
    /* Reject a truncated test file before touching its pages. */
    if (carrier->fixture_fd >= 0 && !valid_fixture(carrier->fixture_fd, carrier->size))
        return fail(env, "tid_carrier_invalid_map");

    if (carrier->size == AW_TID_SLOTS * sizeof(struct session_entry))
        return argc == 1 ? publish(env, carrier, args[0]) : fail(env, "tid_carrier_invalid_call");
    if (argc != 2 || napi_get_value_uint32(env, args[0], &slot) != napi_ok || slot == 0 ||
        napi_typeof(env, args[1], &type) != napi_ok || type != napi_function)
        return fail(env, "tid_carrier_invalid_call");
    pid_t tid = syscall(SYS_gettid);
    struct aw_tid_entry *entry = (struct aw_tid_entry *)carrier->entries + AW_TID_INDEX(tid);
    __u64 expected = 0;
    if (__atomic_load_n(&entry->state, __ATOMIC_ACQUIRE) ||
        !__atomic_compare_exchange_n(&entry->owner, &expected, AW_PID_TGID(carrier->pid, tid),
                                     false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))
        return fail(env, "tid_carrier_slot_collision");
    carrier->active = true;
    __atomic_store_n(&entry->state, AW_TID_STATE(slot, AW_ROLE_AGENT_TOOL), __ATOMIC_RELEASE);
    napi_status status = napi_call_function(env, receiver, args[1], 0, NULL, &result);
    if (carrier->pid != getpid())
        return fail(env, "tid_carrier_forked");
    __atomic_store_n(&entry->state, 0, __ATOMIC_RELEASE);
    __atomic_store_n(&entry->owner, 0, __ATOMIC_RELEASE);
    carrier->active = false;
    if (status == napi_pending_exception)
        return NULL;
    return status == napi_ok ? result : fail(env, "tid_carrier_callback_failed");
}

static napi_value create(napi_env env, napi_callback_info call) {
    size_t argc = 2, len;
    napi_value args[2], fn;
    napi_valuetype type;
    if (napi_get_cb_info(env, call, &argc, args, NULL, NULL) != napi_ok || argc != 2 ||
        napi_typeof(env, args[0], &type) != napi_ok)
        return fail(env, "tid_carrier_invalid_call");

    bool pinned, direct = false;
    int fd;
    if (type == napi_number) {
        napi_get_value_bool(env, args[1], &direct);
        double number;
        if (napi_get_value_double(env, args[0], &number) != napi_ok ||
            !(number >= 0 && number <= INT_MAX) || (int)number != number)
            return fail(env, "tid_carrier_invalid_fd");
        fd = fcntl((int)number, F_DUPFD_CLOEXEC, 0);
        struct stat info;
        pinned = fd >= 0 && fstat(fd, &info) == 0 && !S_ISREG(info.st_mode);
    } else {
        char path[PATH_MAX];
        if (napi_get_value_string_utf8(env, args[0], NULL, 0, &len) != napi_ok ||
            len >= sizeof(path) ||
            napi_get_value_string_utf8(env, args[0], path, sizeof(path), &len) != napi_ok ||
            path[0] != '/' || strlen(path) != len ||
            napi_get_value_bool(env, args[1], &pinned) != napi_ok)
            return fail(env, "tid_carrier_invalid_call");
        union bpf_attr attr = {.pathname = (uintptr_t)path};
        fd = pinned ? syscall(SYS_bpf, BPF_OBJ_GET, &attr, sizeof(attr))
                    : open(path, O_RDWR | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC);
    }
    if (fd < 0)
        return fail(env, "tid_carrier_map_unavailable");

    struct carrier *carrier = calloc(1, sizeof(*carrier));
    if (!carrier) {
        close(fd);
        return fail(env, "tid_carrier_map_unavailable");
    }
    carrier->pid = getpid();
    carrier->fixture_fd = pinned ? -1 : fd;
    carrier->entries = MAP_FAILED;
    size_t stride = direct ? sizeof(struct session_entry) : sizeof(struct aw_tid_entry);
    carrier->size = AW_TID_SLOTS * stride;
    if (pinned ? valid_map(fd, stride) : valid_fixture(fd, carrier->size))
        carrier->entries = mmap(NULL, carrier->size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (pinned)
        close(fd);
    if (carrier->entries == MAP_FAILED || madvise(carrier->entries, carrier->size, MADV_DONTFORK) ||
        napi_create_function(env, "run", NAPI_AUTO_LENGTH, run, carrier, &fn) != napi_ok ||
        napi_add_finalizer(env, fn, carrier, finalize, NULL, NULL) != napi_ok) {
        finalize(env, carrier, NULL);
        return fail(env, "tid_carrier_invalid_map");
    }
    return fn;
}

NAPI_MODULE_INIT() {
    (void)exports;
    napi_value fn;
    if (napi_create_function(env, "create", NAPI_AUTO_LENGTH, create, NULL, &fn) != napi_ok)
        return NULL;
    return fn;
}
