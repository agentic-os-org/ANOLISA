//! 可信启动器的有界任务核验，不依赖 sidecar 枚举业务 /proc，也不改变业务进程。
use crate::session_control::failure;
use agentsight_enforcement_protocol::RemoteError;
use libbpf_rs::{MapFlags, ObjectBuilder};
use std::time::{Duration, Instant};

/// 在实际任务运行时核验 namespace 和原始启动纳秒；普通控制接口不提供该入口。
///
/// 启动器须先从可信分配/对象通道取得 PID namespace 身份；仅有裸 PID 不足以完成核验。
pub fn inspect_instance(
    kernel_pid: u32,
    namespace_inode: u64,
    level: u32,
) -> Result<(u64, u32), RemoteError> {
    if kernel_pid == 0 || namespace_inode == 0 || level >= 32 {
        return Err(failure(
            "invalid_request",
            "complete trusted process namespace required",
        ));
    }
    let mut object = ObjectBuilder::default()
        .open_memory(include_bytes!(concat!(
            env!("OUT_DIR"),
            "/session_identity.bpf.o"
        )))
        .map_err(|error| failure("unsupported_environment", error.to_string()))?
        .load()
        .map_err(|error| failure("unsupported_environment", error.to_string()))?;
    let _link = object
        .prog_mut("inspect_session_instance")
        .ok_or_else(|| failure("internal_error", "instance probe missing"))?
        .attach_raw_tracepoint("sys_enter")
        .map_err(|error| failure("unsupported_environment", error.to_string()))?;
    let map = object
        .map("identity_request")
        .ok_or_else(|| failure("internal_error", "instance identity map missing"))?;
    if map.key_size() != 4 || map.value_size() != 32 {
        return Err(failure(
            "unsupported_environment",
            "instance probe ABI mismatch",
        ));
    }
    let mut request = namespace_inode.to_ne_bytes().to_vec();
    request.extend(0_u64.to_ne_bytes());
    request.extend(kernel_pid.to_ne_bytes());
    request.extend(level.to_ne_bytes());
    request.extend([0; 8]);
    map.update(&0_u32.to_ne_bytes(), &request, MapFlags::ANY)
        .map_err(|error| failure("internal_error", error.to_string()))?;
    let limit = Instant::now() + Duration::from_secs(1);
    loop {
        // 当前任务的采样也由真实 syscall 驱动，不能从 tick 精度的 proc 字段推测。
        // SAFETY: getpid 不改变目标或调用者状态，仅触发本机只读探针。
        unsafe {
            libc::getpid();
        }
        let data = map
            .lookup(&0_u32.to_ne_bytes(), MapFlags::ANY)
            .map_err(|error| failure("internal_error", error.to_string()))?
            .ok_or_else(|| failure("internal_error", "instance probe reply missing"))?;
        if data.len() != 32 {
            return Err(failure(
                "internal_error",
                "instance probe reply ABI mismatch",
            ));
        }
        let complete = u32::from_ne_bytes(
            data[28..32]
                .try_into()
                .map_err(|_| failure("internal_error", "instance probe completion invalid"))?,
        );
        if complete == 1 {
            let start = u64::from_ne_bytes(
                data[8..16]
                    .try_into()
                    .map_err(|_| failure("internal_error", "instance probe start invalid"))?,
            );
            let pid = u32::from_ne_bytes(
                data[24..28]
                    .try_into()
                    .map_err(|_| failure("internal_error", "instance probe local PID invalid"))?,
            );
            if start != 0 && pid != 0 {
                return Ok((start, pid));
            }
        }
        if Instant::now() >= limit {
            return Err(failure(
                "target_identity_unavailable",
                "actual process namespace/start identity not observed",
            ));
        }
        std::thread::sleep(Duration::from_millis(2));
    }
}
