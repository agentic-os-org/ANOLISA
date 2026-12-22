/* Privileged integration test. Only the fresh child receives probes. */
#define _GNU_SOURCE
#include <fcntl.h>
#include <grp.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/wait.h>
#include <unistd.h>
#include "attach.h"

#define CHECK(ok) do { if (!(ok)) { fprintf(stderr, "Failed: %s\n", #ok); exit(1); } } while (0)

int main(int argc, char **argv) {
    CHECK(argc == 2 && getenv("SUDO_UID") && getenv("SUDO_GID"));
    uid_t uid = atoi(getenv("SUDO_UID"));
    gid_t gid = atoi(getenv("SUDO_GID"));
    CHECK(uid && gid);
    LIBBPF_OPTS(bpf_map_create_opts, opts, .map_flags = BPF_F_MMAPABLE);
    int fd = bpf_map_create(BPF_MAP_TYPE_ARRAY, NULL, 4, sizeof(struct aw_uv_row), 1024, &opts);
    CHECK(fd >= 0);
    struct aw_uv_attachment a = {};
    if (!strcmp(argv[1], "--check")) {
        CHECK(!aw_uv_load(&a, fd, "session.bpf.o"));
        struct aw_uv_status stats;
        CHECK(aw_uv_read(&a, &stats) == -EINVAL);
        aw_uv_detach(&a);
        close(fd);
        puts("libuv session profile loaded without attaching probes");
        return 0;
    }
    int node = open(argv[1], O_RDONLY | O_CLOEXEC);
    int gate[2];
    CHECK(node >= 0 && !pipe2(gate, O_CLOEXEC));
    pid_t child = fork();
    CHECK(child >= 0);
    if (!child) {
        close(gate[1]);
        close(fd);
        CHECK(!setgroups(0, NULL) && !setgid(gid) && !setuid(uid));
        CHECK(!prctl(PR_SET_PDEATHSIG, SIGKILL));
        char start;
        CHECK(read(gate[0], &start, 1) == 1);
        char *args[] = {"node", "-e",
            "require('node:fs').promises.stat('.').then(s => { if (!s.isDirectory()) process.exitCode = 1 })",
            NULL};
        char *env[] = {"UV_THREADPOOL_SIZE=1", NULL};
        fexecve(node, args, env);
        _exit(1);
    }
    close(gate[0]);
    CHECK(aw_uv_attach(&a, child, node, node, "session.bpf.o") != 0);
    CHECK(!a.object);
    if (aw_uv_attach(&a, child, node, fd, "session.bpf.o")) {
        // EOF keeps an unverified child from crossing the exec barrier.
        close(gate[1]);
        CHECK(waitpid(child, NULL, 0) == child);
        return 1;
    }
    // In this fixture the child shares the launcher's PID namespace.
    __u32 key = child % 1024;
    struct aw_uv_row marker = {
        .sequence = 2, .owner = ((__u64)child << 32) | child,
        .digest = {1, 2, 3, 4}, .state = 1, .role = 1,
    };
    CHECK(!bpf_map_update_elem(fd, &key, &marker, BPF_ANY));
    CHECK(write(gate[1], "x", 1) == 1);
    int status;
    CHECK(waitpid(child, &status, 0) == child && status == 0);
    struct aw_uv_status stats;
    CHECK(!aw_uv_read(&a, &stats));
    CHECK(!stats.errors && stats.submitted && stats.submitted == stats.entered &&
          stats.entered == stats.cleared);
    for (__u32 i = 0; i < 1024; i++) {
        struct aw_uv_row row;
        CHECK(!bpf_map_lookup_elem(fd, &i, &row));
        if (i == key) {
            CHECK(row.owner == marker.owner && row.sequence == 2);
        } else {
            CHECK(!row.owner && !row.role && !row.state && !(row.sequence & 1));
            for (int j = 0; j < 4; j++)
                CHECK(!row.digest[j]);
        }
    }
    aw_uv_detach(&a);
    close(fd);
    close(node);
    puts("libuv session smoke passed");
}
