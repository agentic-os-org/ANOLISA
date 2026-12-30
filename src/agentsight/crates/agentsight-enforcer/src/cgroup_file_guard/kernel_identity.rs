//! 有界同内核FD身份核验，只读取当前进程的目录对象，不要求业务PID可见。

use std::fs::File;
use std::os::fd::AsRawFd;
use std::os::unix::fs::MetadataExt;

use libbpf_rs::{MapFlags, ObjectBuilder};

use super::{GuardError, bpf_error};

pub(super) fn resolve(directory: &File) -> Result<(u64, Vec<u64>), GuardError> {
    let ns = std::fs::metadata("/proc/self/ns/pid")?;
    let mut request = vec![0_u8; 40 + 4096 * 8];
    request[0..8].copy_from_slice(&ns.dev().to_ne_bytes());
    request[8..16].copy_from_slice(&ns.ino().to_ne_bytes());
    request[16..20].copy_from_slice(&std::process::id().to_ne_bytes());
    request[20..24].copy_from_slice(&(directory.as_raw_fd() as u32).to_ne_bytes());
    let mut object = ObjectBuilder::default()
        .open_memory(include_bytes!(concat!(
            env!("OUT_DIR"),
            "/cgroup_identity.bpf.o"
        )))
        .map_err(bpf_error)?
        .load()
        .map_err(bpf_error)?;
    let program = object
        .prog_mut("resolve_current_cgroup_fd")
        .ok_or(GuardError::Identity("identity program missing"))?;
    let link = program
        .attach_raw_tracepoint("sys_enter")
        .map_err(bpf_error)?;
    let map = object
        .map("identity")
        .ok_or(GuardError::Identity("identity map missing"))?;
    if map.key_size() != 4 || map.value_size() != request.len() as u32 {
        return Err(GuardError::Identity("identity map ABI mismatch"));
    }
    map.update(&0_u32.to_ne_bytes(), &request, MapFlags::ANY)
        .map_err(bpf_error)?;
    // getpgid只触发当前任务的只读身份采样，不迁移、暂停或修改业务。
    unsafe {
        libc::syscall(libc::SYS_getpgid, 0);
    }
    let value = map
        .lookup(&0_u32.to_ne_bytes(), MapFlags::ANY)
        .map_err(bpf_error)?
        .ok_or(GuardError::Identity("identity result missing"))?;
    drop(link);
    if value.len() != request.len() {
        return Err(GuardError::Identity("identity result size mismatch"));
    }
    let done = u32::from_ne_bytes(
        value[24..28]
            .try_into()
            .map_err(|_| GuardError::Identity("identity result malformed"))?,
    );
    let level = u32::from_ne_bytes(
        value[28..32]
            .try_into()
            .map_err(|_| GuardError::Identity("identity level malformed"))?,
    ) as usize;
    let id = u64::from_ne_bytes(
        value[32..40]
            .try_into()
            .map_err(|_| GuardError::Identity("identity ID malformed"))?,
    );
    if done != 1 || level >= 4096 || id == 0 {
        return Err(GuardError::Identity(
            "kernel directory identity unavailable",
        ));
    }
    let ancestors = value[40..40 + (level + 1) * 8]
        .chunks_exact(8)
        .map(|bytes| {
            let mut data = [0; 8];
            data.copy_from_slice(bytes);
            u64::from_ne_bytes(data)
        })
        .collect::<Vec<_>>();
    if ancestors.last().copied() != Some(id) {
        return Err(GuardError::Identity("kernel ancestor identity mismatch"));
    }
    Ok((id, ancestors))
}
