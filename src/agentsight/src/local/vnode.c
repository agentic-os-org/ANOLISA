// Observe writable regular-file descriptors using the layout of the installed Darwin SDK.
#include <fcntl.h>
#include <libproc.h>
#include <mach/mach_time.h>
#include <stdint.h>
#include <string.h>
#include <sys/stat.h>

int agentsight_writable_vnode(int pid, int fd, uint64_t *dev, uint64_t *ino,
                             int64_t *stamp, char *path, size_t capacity) {
    struct vnode_fdinfowithpath info;
    if (proc_pidfdinfo(pid, fd, PROC_PIDFDVNODEPATHINFO, &info, sizeof(info)) != sizeof(info))
        return 0;
    const struct vinfo_stat *stat = &info.pvip.vip_vi.vi_stat;
    if (!(info.pfi.fi_openflags & FWRITE) || !S_ISREG(stat->vst_mode))
        return 0;
    *dev = stat->vst_dev;
    *ino = stat->vst_ino;
    *stamp = stat->vst_mtime * 1000000000LL + stat->vst_mtimensec;
    strlcpy(path, info.pvip.vip_path, capacity);
    return path[0] != '\0';
}

int agentsight_timebase(uint32_t *numer, uint32_t *denom) {
    mach_timebase_info_data_t info;
    if (mach_timebase_info(&info) != KERN_SUCCESS || !info.denom) return 0;
    *numer = info.numer;
    *denom = info.denom;
    return 1;
}
