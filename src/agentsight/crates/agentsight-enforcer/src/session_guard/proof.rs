//! 可信部署实例证明的类型和范围校验；普通 UDS 不能自行提交内核身份。
use crate::session_control::failure;
use agentsight_enforcement_protocol::{CgroupHierarchy, CgroupId, RemoteError};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

/// 仅由部署侧私有配置/可信启动器交付，普通控制请求只能引用 instance_key。
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SessionInstanceProof {
    /// 可信配置中的对象键，不是 PID。
    pub instance_key: Uuid,
    /// 对应的真实容器根。
    pub cgroup_id: CgroupId,
    /// 控制器身份不能混用。
    pub hierarchy: CgroupHierarchy,
    /// 内核启动身份。
    pub kernel_boot_id: Uuid,
    /// 可信启动器取得的初始 namespace TGID。
    pub kernel_pid: u32,
    /// 内核原始 start_boottime 纳秒，不能用 /proc stat 的 tick 近似代替。
    pub start_boottime_ns: u64,
    /// 业务 PID namespace 的 inode。
    pub pid_namespace_inode: u64,
    /// 对应的内核 namespace 层级。
    pub pid_namespace_level: u32,
    /// 所有需要会话身份的目录，必须在正确业务视图中解析。
    pub managed_directories: Vec<String>,
}
impl SessionInstanceProof {
    /// 格式校验不代表可信实例已经在内核中匹配。
    pub fn validate(&self) -> Result<(), RemoteError> {
        if self.instance_key.is_nil()
            || self.kernel_boot_id.is_nil()
            || self.kernel_pid == 0
            || self.start_boottime_ns == 0
            || self.pid_namespace_inode == 0
            || self.pid_namespace_level >= 32
        {
            return Err(failure(
                "invalid_request",
                "invalid trusted session instance proof",
            ));
        }
        if self.pid_namespace_inode > u64::from(u32::MAX) {
            return Err(failure(
                "invalid_request",
                "PID namespace inode out of range",
            ));
        }
        Self::validate_directories(&self.managed_directories)
    }

    pub(super) fn validate_directories(paths: &[String]) -> Result<(), RemoteError> {
        if paths.is_empty() || paths.len() > 64 {
            return Err(failure(
                "invalid_request",
                "expected 1 to 64 managed directories",
            ));
        }
        for (index, path) in paths.iter().enumerate() {
            if path == "/"
                || !path.starts_with('/')
                || path.len() > 4096
                || path.chars().any(char::is_control)
                || path
                    .split('/')
                    .skip(1)
                    .any(|part| part.is_empty() || matches!(part, "." | ".."))
            {
                return Err(failure(
                    "invalid_request",
                    "normalized managed directory required",
                ));
            }
            if paths[..index].iter().any(|other| {
                std::path::Path::new(path).starts_with(other)
                    || std::path::Path::new(other).starts_with(path)
            }) {
                return Err(failure(
                    "scope_overlap",
                    "managed session directories must not overlap",
                ));
            }
        }
        Ok(())
    }
}
