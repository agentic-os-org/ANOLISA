//! Verify that pre-opened non-stdio descriptors cannot survive exec.

use std::fs::File;
use std::io::{BufRead as _, BufReader, Read as _};

use rustix::fs::{self, Mode, OFlags, ResolveFlags};

use crate::{LandlockError, invalid};

pub(super) fn verify_close_on_exec() -> Result<(), LandlockError> {
    // The bulk operation can fall back to individual updates. Neither path
    // reports failure through close_fds, so verify the kernel's final state.
    close_fds::set_fds_cloexec(3, &[]);

    let directory_flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::CLOEXEC;
    let procfs = fs::open("/proc", directory_flags | OFlags::NOFOLLOW, Mode::empty())?;
    if fs::fstatfs(&procfs)?.f_type != fs::PROC_SUPER_MAGIC {
        return Err(invalid(
            "/proc does not provide kernel descriptor information",
        ));
    }

    // Resolve self inside the verified procfs mount. Nested mount points can
    // otherwise supply an untrustworthy view of the descriptor table.
    let resolve = ResolveFlags::BENEATH | ResolveFlags::NO_XDEV | ResolveFlags::NO_MAGICLINKS;
    let fdinfo = fs::openat2(
        &procfs,
        "self/fdinfo",
        directory_flags,
        Mode::empty(),
        resolve,
    )?;
    for item in fs::Dir::read_from(&fdinfo)? {
        let item = item?;
        let name = item.file_name();
        if matches!(name.to_bytes(), b"." | b"..") {
            continue;
        }
        let fd = name
            .to_str()
            .ok()
            .and_then(|name| name.parse::<u32>().ok())
            .ok_or_else(|| invalid("invalid entry in /proc/self/fdinfo"))?;
        if fd < 3 {
            continue;
        }
        let info = fs::openat2(
            &fdinfo,
            name,
            OFlags::RDONLY | OFlags::CLOEXEC,
            Mode::empty(),
            resolve | ResolveFlags::NO_SYMLINKS,
        )?;
        let flags = descriptor_flags(File::from(info))?;
        if flags & u64::from(OFlags::CLOEXEC.bits()) == 0 {
            return Err(invalid(format!("descriptor {fd} is missing close-on-exec")));
        }
    }
    Ok(())
}

fn descriptor_flags(file: File) -> Result<u64, LandlockError> {
    // Current fdinfo flags include O_CLOEXEC when FD_CLOEXEC is set.
    // The flags line precedes type-specific data and fits within this bound.
    for line in BufReader::new(file).take(512).lines() {
        let line = line?;
        if let Some(value) = line.strip_prefix("flags:") {
            return u64::from_str_radix(value.trim(), 8)
                .map_err(|_| invalid("invalid flags in /proc/self/fdinfo"));
        }
    }
    Err(invalid("missing flags in /proc/self/fdinfo"))
}
