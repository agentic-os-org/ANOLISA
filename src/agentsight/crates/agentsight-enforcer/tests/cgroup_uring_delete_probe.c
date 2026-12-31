// SPDX-License-Identifier: GPL-2.0
// 有界合成文件探测：真正提交UNLINKAT，区分ring初始化失败与文件删除被拒绝。
#define _GNU_SOURCE
#include <linux/io_uring.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <sys/poll.h>
#include <unistd.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <errno.h>
#include <stdlib.h>

static int failed(const char *phase, int error)
{
    printf("{\"ok\":false,\"submitted\":false,\"phase\":\"%s\",\"errno\":%d}\n", phase, error);
    return 0;
}
int main(int argc, char **argv)
{
    if (argc != 3) return 2;
    alarm(5);
    struct io_uring_params p = {};
    int fd = syscall(__NR_io_uring_setup, 2, &p);
    if (fd < 0) return failed("setup", errno);
    size_t sq_size = p.sq_off.array + p.sq_entries * sizeof(unsigned);
    size_t cq_size = p.cq_off.cqes + p.cq_entries * sizeof(struct io_uring_cqe);
    int single = p.features & IORING_FEAT_SINGLE_MMAP;
    if (single && cq_size > sq_size) sq_size = cq_size;
    void *sq = mmap(NULL, sq_size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, IORING_OFF_SQ_RING);
    if (sq == MAP_FAILED) { int error = errno; close(fd); return failed("mmap_sq", error); }
    void *cq = single ? sq : mmap(NULL, cq_size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, IORING_OFF_CQ_RING);
    if (cq == MAP_FAILED) { int error = errno; munmap(sq, sq_size); close(fd); return failed("mmap_cq", error); }
    struct io_uring_sqe *sqes = mmap(NULL, p.sq_entries * sizeof(*sqes), PROT_READ | PROT_WRITE,
                                    MAP_SHARED, fd, IORING_OFF_SQES);
    if (sqes == MAP_FAILED) {
        int error = errno;
        if (!single) munmap(cq, cq_size);
        munmap(sq, sq_size); close(fd);
        return failed("mmap_sqes", error);
    }
    unsigned *tail = (void *)((char *)sq + p.sq_off.tail);
    unsigned *mask = (void *)((char *)sq + p.sq_off.ring_mask);
    unsigned *array = (void *)((char *)sq + p.sq_off.array);
    unsigned position = __atomic_load_n(tail, __ATOMIC_ACQUIRE);
    struct io_uring_sqe *entry = &sqes[0];
    memset(entry, 0, sizeof(*entry));
    entry->opcode = IORING_OP_UNLINKAT;
    entry->fd = AT_FDCWD;
    entry->addr = (unsigned long)argv[1];
    entry->user_data = 1;
    if (!strcmp(argv[2], "async")) entry->flags = IOSQE_ASYNC;
    array[position & *mask] = 0;
    __atomic_store_n(tail, position + 1, __ATOMIC_RELEASE);
    int entered = syscall(__NR_io_uring_enter, fd, 1, 0, 0, NULL, 0);
    int error = errno;
    int result = 0;
    if (entered != 1) {
        failed("submit", entered < 0 ? error : EIO);
    } else {
        struct pollfd event = { .fd = fd, .events = POLLIN };
        unsigned *head = (void *)((char *)cq + p.cq_off.head);
        unsigned *end = (void *)((char *)cq + p.cq_off.tail);
        unsigned *cq_mask = (void *)((char *)cq + p.cq_off.ring_mask);
        unsigned start = __atomic_load_n(head, __ATOMIC_ACQUIRE);
        if (start == __atomic_load_n(end, __ATOMIC_ACQUIRE) && poll(&event, 1, 4000) <= 0) {
            failed("completion_timeout", ETIMEDOUT);
        } else if (start == __atomic_load_n(end, __ATOMIC_ACQUIRE)) {
            failed("missing_completion", EIO);
        } else {
            struct io_uring_cqe *values = (void *)((char *)cq + p.cq_off.cqes);
            struct io_uring_cqe completed = values[start & *cq_mask];
            __atomic_store_n(head, start + 1, __ATOMIC_RELEASE);
            if (completed.user_data != 1) {
                failed("completion_mismatch", EIO);
            } else {
                printf("{\"ok\":%s,\"submitted\":true,\"phase\":\"completion\",\"result\":%d,\"errno\":%d,\"forced_async\":%s}\n",
                       completed.res == 0 ? "true" : "false", completed.res,
                       completed.res < 0 ? -completed.res : 0, entry->flags & IOSQE_ASYNC ? "true" : "false");
            }
        }
    }
    munmap(sqes, p.sq_entries * sizeof(*sqes));
    if (!single) munmap(cq, cq_size);
    munmap(sq, sq_size); close(fd);
    return result;
}
