#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <sched.h>
#include <signal.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <unistd.h>

static pid_t initial_pid;

__attribute__((constructor)) static void remember_initial_pid(void) {
    initial_pid = getpid();
}

/* Simulate mapping denials without changing the host's security policy. */
static int open_checked(int dirfd, const char *path, int flags, mode_t mode) {
    const char *mapping = NULL;
    if (strcmp(path, "/proc/self/setgroups") == 0)
        mapping = "setgroups";
    else if (strcmp(path, "/proc/self/uid_map") == 0)
        mapping = "uid_map";
    else if (strcmp(path, "/proc/self/gid_map") == 0)
        mapping = "gid_map";
    if (mapping) {
        const char *denied = getenv("AGENT_MEMORY_TEST_DENY_MAPPING");
        if (denied && strcmp(mapping, denied) == 0) {
            errno = EACCES;
            return -1;
        }
        /* A simulated unshare must never write the caller's real maps. */
        if (getenv("AGENT_MEMORY_TEST_FAKE_UNSHARE"))
            return (int)syscall(SYS_openat, AT_FDCWD, "/dev/null", flags, mode);
    }
    return (int)syscall(SYS_openat, dirfd, path, flags, mode);
}

static mode_t open_mode(int flags, va_list args) {
    if ((flags & O_CREAT) || (flags & O_TMPFILE) == O_TMPFILE)
        return (mode_t)va_arg(args, int);
    return 0;
}

int open(const char *path, int flags, ...) {
    va_list args;
    va_start(args, flags);
    mode_t mode = open_mode(flags, args);
    va_end(args);
    return open_checked(AT_FDCWD, path, flags, mode);
}

int open64(const char *path, int flags, ...) {
    va_list args;
    va_start(args, flags);
    mode_t mode = open_mode(flags, args);
    va_end(args);
    return open_checked(AT_FDCWD, path, flags, mode);
}

int unshare(int flags) {
    const char *child_failure = getenv("AGENT_MEMORY_TEST_PROBE_CHILD_FAILURE");
    if ((flags & CLONE_NEWUSER) && getpid() != initial_pid && child_failure) {
        if (strcmp(child_failure, "signal") == 0) {
            kill(getpid(), SIGKILL);
            _exit(127);
        }
        if (strcmp(child_failure, "exit") == 0)
            _exit(42);
        if (strcmp(child_failure, "unshare") == 0) {
            errno = EPERM;
            return -1;
        }
    }
    if ((flags & CLONE_NEWUSER) && getenv("AGENT_MEMORY_TEST_FAKE_UNSHARE"))
        return 0;
    return (int)syscall(SYS_unshare, flags);
}

/* Exercise the preflight infrastructure failure without exhausting the host. */
pid_t fork(void) {
    if (getenv("AGENT_MEMORY_TEST_FAIL_FORK")) {
        errno = EAGAIN;
        return -1;
    }
#ifdef SYS_fork
    return (pid_t)syscall(SYS_fork);
#else
    /* AArch64 has no fork syscall. SIGCHLD alone gives fork semantics
       with a private copy of the calling thread's stack. */
    return (pid_t)syscall(SYS_clone, SIGCHLD, NULL, NULL, NULL, 0UL);
#endif
}
