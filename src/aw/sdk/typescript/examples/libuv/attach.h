/* Optional libbpf integration for a trusted launcher. Never run in the agent. */
#ifndef AW_UV_ATTACH_H
#define AW_UV_ATTACH_H

#include <bpf/bpf.h>
#include <bpf/libbpf.h>
#include <errno.h>
#include <stdio.h>
#include <sys/stat.h>
#include "session.h"

struct aw_uv_attachment {
    struct bpf_object *object;
    struct bpf_link *links[4];
    int status_fd;
};

static inline void aw_uv_detach(struct aw_uv_attachment *a) {
    for (int i = 3; i >= 0; i--)
        bpf_link__destroy(a->links[i]);
    bpf_object__close(a->object);
    *a = (struct aw_uv_attachment){0};
}

static inline int aw_uv_read(struct aw_uv_attachment *a, struct aw_uv_status *out) {
    __u32 zero = 0;
    return a && a->links[3] ? bpf_map_lookup_elem(a->status_fd, &zero, out) : -EINVAL;
}

static const struct { const char *program; const char *symbol; int ret; } aw_uv_probes[] = {
    {"complete", "uv__fs_done", 0},
    {"leave_file", "uv__fs_work", 1},
    {"enter_file", "uv__fs_work", 0},
    {"submit", "uv__work_submit", 0},
};

/* Load the actual profile before attaching any link. Kernel release strings
 * cannot tell whether a vendor backported the verifier and atomic operations. */
static inline int aw_uv_load(struct aw_uv_attachment *a, int table_fd, const char *object_path) {
    struct bpf_map_info info = {};
    __u32 size = sizeof(info);
    if (!a || a->object || !object_path || bpf_obj_get_info_by_fd(table_fd, &info, &size) ||
        info.type != BPF_MAP_TYPE_ARRAY || info.key_size != sizeof(__u32) ||
        info.value_size != sizeof(struct aw_uv_row) || info.max_entries != 1024 ||
        !(info.map_flags & BPF_F_MMAPABLE))
        return -EINVAL;
    a->object = bpf_object__open_file(object_path, NULL);
    if (!a->object)
        return -errno;
    struct bpf_map *rows = bpf_object__find_map_by_name(a->object, "rows");
    int err = rows ? bpf_map__reuse_fd(rows, table_fd) : -ENOENT;
    if (err)
        goto fail;
    for (unsigned i = 0; i < sizeof(aw_uv_probes) / sizeof(*aw_uv_probes); i++) {
        struct bpf_program *program = bpf_object__find_program_by_name(a->object, aw_uv_probes[i].program);
        err = program ? bpf_program__set_type(program, BPF_PROG_TYPE_KPROBE) : -ENOENT;
        if (err)
            goto fail;
    }
    err = bpf_object__load(a->object);
    if (err) {
        fprintf(stderr, "libuv profile load failed (%d). Check BPF privileges, the PID "
                        "namespace helper and 64-bit BPF_CMPXCHG support.\n", err);
        goto fail;
    }
    a->status_fd = bpf_object__find_map_fd_by_name(a->object, "status");
    if (a->status_fd >= 0)
        return 0;
    err = a->status_fd;
fail:
    aw_uv_detach(a);
    return err;
}

/* Before exec, hold the new child behind a startup barrier. The caller verifies
 * the executable, object, instance and delegated table. All inputs are borrowed.
 * The launcher runs in the initial PID namespace and uses the host child PID. */
static inline int aw_uv_attach(struct aw_uv_attachment *a, pid_t child, int node_fd,
                               int table_fd, const char *object_path) {
    if (child <= 0 || node_fd < 0)
        return -EINVAL;
    struct stat ns;
    char path[64];
    snprintf(path, sizeof(path), "/proc/%d/ns/pid", child);
    if (stat(path, &ns))
        return -errno;
    int err = aw_uv_load(a, table_fd, object_path);
    if (err)
        return err;
    __u32 zero = 0;
    struct aw_uv_status status = {.device = ns.st_dev, .inode = ns.st_ino, .tgid = child};
    if (bpf_map_update_elem(a->status_fd, &zero, &status, BPF_ANY)) {
        err = -errno;
        goto fail;
    }
    snprintf(path, sizeof(path), "/proc/self/fd/%d", node_fd);
    for (unsigned i = 0; i < sizeof(aw_uv_probes) / sizeof(*aw_uv_probes); i++) {
        const char *symbol = aw_uv_probes[i].symbol;
        struct bpf_program *program = bpf_object__find_program_by_name(a->object, aw_uv_probes[i].program);
        struct bpf_uprobe_opts opts = {
            .sz = sizeof(opts), .retprobe = aw_uv_probes[i].ret, .func_name = symbol,
        };
        a->links[i] = bpf_program__attach_uprobe_opts(program, child, path, 0, &opts);
        if (!a->links[i]) {
            err = -errno;
            fprintf(stderr, "libuv attach failed for %s (%d). Check the verified Node build.\n",
                    symbol, err);
            goto fail;
        }
    }
    return 0;
fail:
    aw_uv_detach(a);
    return err;
}
#endif
