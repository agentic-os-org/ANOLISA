//! 读取真实FD的inode分配代际；不读取文件内容、不增加SecCore职责。
use super::{GuardError, bpf_error};
use libbpf_rs::{MapFlags, ObjectBuilder};
use std::fs::File;
use std::os::fd::AsRawFd;
use std::os::unix::fs::MetadataExt;

/// 与一次inode分配绑定的身份，不是文件内容版本。
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct FileObjectIdentity {
    /// 完整inode编号。
    pub inode: u64,
    /// 内核编码的设备编号。
    pub device: u32,
    /// inode分配代际；某些文件系统为0，不能据此保证跨退出身份稳定。
    pub allocation_generation: u32,
}

/// 每批最多64个FD，从当前进程的真实文件表核验，临时BPF对象在返回时释放。
pub fn inspect_file_objects(files: &[&File]) -> Result<Vec<FileObjectIdentity>, GuardError> {
    if files.is_empty() {
        return Ok(Vec::new());
    }
    if files.len() > 4096 {
        return Err(GuardError::Capacity("file identity inspection"));
    }
    let namespace = std::fs::metadata("/proc/self/ns/pid")?;
    let mut object = ObjectBuilder::default()
        .open_memory(include_bytes!(concat!(
            env!("OUT_DIR"),
            "/file_identity.bpf.o"
        )))
        .map_err(bpf_error)?
        .load()
        .map_err(bpf_error)?;
    let link = object
        .prog_mut("capture_file_identities")
        .ok_or(GuardError::Identity("file identity program missing"))?
        .attach_raw_tracepoint("sys_enter")
        .map_err(bpf_error)?;
    let map = object
        .map("identities")
        .ok_or(GuardError::Identity("file identity map missing"))?;
    if map.value_size() != 32 + 64 * 24 || map.key_size() != 4 {
        return Err(GuardError::Identity("file identity map ABI mismatch"));
    }
    let mut result = Vec::with_capacity(files.len());
    for batch in files.chunks(64) {
        let mut request = vec![0_u8; 32 + 64 * 24];
        request[0..8].copy_from_slice(&namespace.dev().to_ne_bytes());
        request[8..16].copy_from_slice(&namespace.ino().to_ne_bytes());
        request[16..20].copy_from_slice(&std::process::id().to_ne_bytes());
        request[20..24].copy_from_slice(&(batch.len() as u32).to_ne_bytes());
        for (index, file) in batch.iter().enumerate() {
            request[32 + index * 24..36 + index * 24]
                .copy_from_slice(&(file.as_raw_fd() as u32).to_ne_bytes());
        }
        map.update(&0_u32.to_ne_bytes(), &request, MapFlags::ANY)
            .map_err(bpf_error)?;
        // SAFETY: getpgid仅触发当前进程的只读采样，不影响业务。
        unsafe {
            libc::syscall(libc::SYS_getpgid, 0);
        }
        let reply = map
            .lookup(&0_u32.to_ne_bytes(), MapFlags::ANY)
            .map_err(bpf_error)?
            .ok_or(GuardError::Identity("file identity reply missing"))?;
        if reply.len() != request.len() || number(&reply[24..28]) != 1 {
            return Err(GuardError::Identity("file identity reply incomplete"));
        }
        for (index, file) in batch.iter().enumerate() {
            let value = &reply[32 + index * 24..56 + index * 24];
            if number(&value[20..24]) != 0 {
                return Err(GuardError::Identity("kernel file identity read failed"));
            }
            let mut bytes = [0; 8];
            bytes.copy_from_slice(&value[8..16]);
            let identity = FileObjectIdentity {
                inode: u64::from_ne_bytes(bytes),
                device: number(&value[16..20]),
                allocation_generation: number(&value[4..8]),
            };
            let metadata = file.metadata()?;
            let device = encode_device(metadata.dev())?;
            if identity.inode != metadata.ino() || identity.device != device {
                return Err(GuardError::Identity("FD and kernel file identity mismatch"));
            }
            result.push(identity);
        }
    }
    drop(link);
    Ok(result)
}
pub(super) fn encode_device(dev: u64) -> Result<u32, GuardError> {
    let major = libc::major(dev);
    let minor = libc::minor(dev);
    if major >= 4096 || minor >= 1 << 20 {
        return Err(GuardError::InvalidFile(
            "device exceeds kernel identity encoding",
        ));
    }
    Ok((major << 20) | minor)
}

pub(super) fn number(value: &[u8]) -> u32 {
    let mut bytes = [0; 4];
    bytes.copy_from_slice(value);
    u32::from_ne_bytes(bytes)
}
