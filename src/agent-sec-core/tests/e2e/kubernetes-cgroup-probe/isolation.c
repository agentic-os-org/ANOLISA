// SPDX-License-Identifier: Apache-2.0
// Exercise the helper's private setup and query routines without a test-only CLI.
#define main helper_main
#include "snapshot.c"
#undef main
#include <pthread.h>
#include <stdlib.h>

#define CHECK(cond) do { \
    if (!(cond)) { \
        fprintf(stderr, "check failed at %s:%d: %s\n", __FILE__, __LINE__, #cond); \
        return 1; \
    } \
} while (0)

static void *other_thread(void *unused)
{
    static int failed;
    (void)unused;
    return syscall(SYS_getpgid, 0) < 0 ? &failed : NULL;
}

int main(int argc, char **argv)
{
    if (argc >= 3 && !strcmp(argv[1], "limit")) {
        for (int cap = 0; cap <= 63; ++cap) {
            if (cap == CAP_BPF || cap == CAP_PERFMON)
                continue;
            if (prctl(PR_CAPBSET_DROP, cap, 0, 0, 0) && errno != EINVAL) {
                fprintf(stderr, "drop capability %d: %s\n", cap, strerror(errno));
                return 1;
            }
        }
        CHECK(!restrict_caps((1U << (CAP_BPF - 32)) | (1U << (CAP_PERFMON - 32))));
        CHECK(!prctl(PR_SET_NO_NEW_PRIVS, 1L, 0L, 0L, 0L));
        execvp(argv[2], &argv[2]);
        fprintf(stderr, "exec %s: %s\n", argv[2], strerror(errno));
        return 127;
    }
    if (argc == 2 && !strcmp(argv[1], "noise")) {
        CHECK(!other_thread(NULL));
        puts("ready");
        fflush(stdout);
        for (;;)
            CHECK(!other_thread(NULL));
    }
    CHECK(argc == 6);
    struct bpf_object *obj = bpf_object__open_file(OBJECT_PATH, NULL);
    CHECK(obj && !libbpf_get_error(obj) && !bpf_object__load(obj));
    CHECK(!add_owners(bpf_object__find_map_fd_by_name(obj, "owner"), argv[1], argv[2]));
    size_t page = (size_t)sysconf(_SC_PAGESIZE);
    struct observation *out = mmap(NULL, page, PROT_READ | PROT_WRITE, MAP_SHARED,
        bpf_object__find_map_fd_by_name(obj, "observation"), 0);
    CHECK(out != MAP_FAILED && !init_requester(out));
    struct bpf_link *link = bpf_program__attach_raw_tracepoint(
        bpf_object__find_program_by_name(obj, "snapshot"), "sys_enter");
    CHECK(link && !libbpf_get_error(link) && !restrict_caps(0));
    prepare_query(out, argv[3]);
    struct observation armed;
    memcpy(&armed, out, sizeof(armed));
    CHECK(armed.state == SNAPSHOT_UNOBSERVED && !armed.id);
    pthread_t thread;
    CHECK(!pthread_create(&thread, NULL, other_thread, NULL));
    void *result;
    CHECK(!pthread_join(thread, &result));
    CHECK(!result);
    __atomic_thread_fence(__ATOMIC_ACQUIRE);
    CHECK(!memcmp(&armed, out, sizeof(armed)));

    CHECK(syscall(SYS_getpgid, 0) >= 0);
    __atomic_thread_fence(__ATOMIC_ACQUIRE);
    CHECK(out->state == SNAPSHOT_COMPLETE);
    CHECK(out->hierarchy == (unsigned int)(!strcmp(argv[4], "v1_memory") ? V1_MEMORY : V2_UNIFIED));
    CHECK(out->id == strtoull(argv[5], NULL, 10));
    CHECK(out->root_level >= 2 && out->root_level < 4096);
    printf("%u\n", out->root_level);
    bpf_link__destroy(link);
    munmap(out, page);
    bpf_object__close(obj);
}
