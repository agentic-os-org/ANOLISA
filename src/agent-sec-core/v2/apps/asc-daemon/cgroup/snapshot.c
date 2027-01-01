// SPDX-License-Identifier: Apache-2.0
#define _GNU_SOURCE
#include <bpf/bpf.h>
#include <bpf/libbpf.h>
#include <errno.h>
#include <limits.h>
#include <linux/capability.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>
#include "snapshot.h"

#ifndef OBJECT_PATH
#define OBJECT_PATH "/usr/libexec/agent-sec/kubernetes-memory-cgroup.bpf.o"
#endif

static int restrict_caps(unsigned int high)
{
    struct __user_cap_header_struct header = { _LINUX_CAPABILITY_VERSION_3, 0 };
    struct __user_cap_data_struct caps[2] = {};
    caps[1].effective = caps[1].permitted = high;
    return syscall(SYS_capset, &header, caps);
}

static int valid_id(const char *id)
{
    return strlen(id) == CGROUP_ID_LEN && strspn(id, "0123456789abcdef") == CGROUP_ID_LEN;
}

static int add_owners(int fd, const char *uid, const char *observer)
{
    struct owner tag = {};
    unsigned int systemd = 0;
    snprintf(tag.pod, sizeof(tag.pod), "pod%s", uid);
    memcpy(tag.container, observer, CGROUP_ID_LEN);
    if (bpf_map_update_elem(fd, &tag, &systemd, BPF_NOEXIST))
        return -1;

    char escaped[37];
    memcpy(escaped, uid, sizeof(escaped));
    for (char *p = escaped; *p; ++p)
        if (*p == '-')
            *p = '_';
    systemd = 1;
    const char *prefixes[] = {"kubepods", "kubepods-burstable", "kubepods-besteffort"};
    snprintf(tag.container, sizeof(tag.container), SCOPE_PREFIX "%s" SCOPE_SUFFIX, observer);
    for (size_t i = 0; i < sizeof(prefixes) / sizeof(prefixes[0]); ++i) {
        memset(tag.pod, 0, sizeof(tag.pod));
        snprintf(tag.pod, sizeof(tag.pod), "%s-pod%s.slice", prefixes[i], escaped);
        if (bpf_map_update_elem(fd, &tag, &systemd, BPF_NOEXIST))
            return -1;
    }
    return 0;
}

static int init_requester(struct observation *out)
{
    struct stat ns;
    long tid = syscall(SYS_gettid);
    if (stat("/proc/thread-self/ns/pid", &ns) || !ns.st_ino ||
        tid <= 0 || (unsigned long)tid > UINT_MAX)
        return -1;
    memset(out, 0, sizeof(*out));
    out->ns_dev = (unsigned long long)ns.st_dev;
    out->ns_ino = (unsigned long long)ns.st_ino;
    out->tid = (unsigned int)tid;
    out->state = SNAPSHOT_INCOMPLETE;
    __atomic_thread_fence(__ATOMIC_RELEASE);
    return 0;
}

static void prepare_query(struct observation *out, const char *line)
{
    reset_query(out);
    memcpy(out->target, line, CGROUP_ID_LEN);
    snprintf(out->scope, sizeof(out->scope), SCOPE_PREFIX "%.*s" SCOPE_SUFFIX, CGROUP_ID_LEN, line);
    __atomic_thread_fence(__ATOMIC_RELEASE);
    out->state = SNAPSHOT_UNOBSERVED;
    __atomic_thread_fence(__ATOMIC_SEQ_CST);
}

int main(int argc, char **argv)
{
    if (argc != 3 || strlen(argv[1]) != 36 || !valid_id(argv[2]))
        return 2;
    struct rlimit budget = {RLIM_INFINITY, RLIM_INFINITY};
    if (setrlimit(RLIMIT_MEMLOCK, &budget) && errno != EPERM)
        return 3;
    if (prctl(PR_SET_NO_NEW_PRIVS, 1L, 0L, 0L, 0L) ||
        restrict_caps((1U << (CAP_BPF - 32)) | (1U << (CAP_PERFMON - 32))))
        return 4;
    struct bpf_object *object = bpf_object__open_file(OBJECT_PATH, NULL);
    if (libbpf_get_error(object) || !object || bpf_object__load(object))
        return 5;
    if (add_owners(bpf_object__find_map_fd_by_name(object, "owner"), argv[1], argv[2]))
        return 6;
    size_t page = (size_t)sysconf(_SC_PAGESIZE);
    struct observation *out = mmap(NULL, page, PROT_READ | PROT_WRITE, MAP_SHARED,
        bpf_object__find_map_fd_by_name(object, "observation"), 0);
    if (out == MAP_FAILED || init_requester(out))
        return 7;
    struct bpf_link *link = bpf_program__attach_raw_tracepoint(bpf_object__find_program_by_name(object, "snapshot"), "sys_enter");
    if (libbpf_get_error(link) || !link || restrict_caps(0))
        return 8;
    char line[CGROUP_ID_LEN + 2];
    while (fgets(line, sizeof(line), stdin)) {
        line[strcspn(line, "\n")] = '\0';
        if (!valid_id(line))
            break;
        prepare_query(out, line);
        syscall(SYS_getpgid, 0);
        __atomic_thread_fence(__ATOMIC_ACQUIRE);
        if (out->state == SNAPSHOT_COMPLETE && out->id > 1 &&
            (out->hierarchy == V1_MEMORY || out->hierarchy == V2_UNIFIED))
            printf("%s %llu %u\n", out->hierarchy == V1_MEMORY ? "v1_memory" : "v2_unified",
                out->id, out->root_level);
        else if (out->state == SNAPSHOT_COMPLETE)
            puts("target unavailable");
        else if (out->state == SNAPSHOT_TRUNCATED)
            puts("capacity exceeded");
        else
            puts("unsupported layout");
        fflush(stdout);
    }
    bpf_link__destroy(link);
    munmap(out, page);
    bpf_object__close(object);
    return 0;
}
