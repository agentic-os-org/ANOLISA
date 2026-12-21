//! 受信对象通道的辅助契约；不改变 SecCore 的 cgroup 控制请求。

use serde::{Deserialize, Serialize};

use crate::{CgroupControlError, CgroupPolicyRequest, CgroupTarget, FileProtectionTargetKind};

/// 对象通道支持的版本。
pub const CGROUP_OBJECT_VERSION: u16 = 1;
/// 首个为 cgroup 目录，其后按策略 target 顺序提供最多 64 个文件。
pub const MAX_CGROUP_OBJECT_FDS: usize = 65;
/// 一份辅助元数据的最大字节数，超限整份拒绝。
pub const MAX_CGROUP_OBJECT_BYTES: usize = 64 * 1024;

/// 一个 SEQPACKET 报文及对应 SCM_RIGHTS 对象引用。
///
/// 没有 FD 数字或宿主路径：FD 0 为根目录，FD 1..N 与 policy.targets 一一对应。
/// 提供者必须保证路径来自 target.file_view_generation 所标识的业务视图。
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CgroupObjectManifest {
    /// 辅助协议版本，不能与控制面版本混用。
    pub version: u16,
    /// 全部容器身份，与控制面登记请求必须逐字段一致。
    pub target: CgroupTarget,
    /// None 只交付根；Some 同时交付目标策略对应的精确文件。
    pub policy: Option<CgroupPolicyRequest>,
}

impl CgroupObjectManifest {
    /// 元数据校验失败不得接收为可执行的对象集合。
    pub fn validate(&self) -> Result<(), CgroupControlError> {
        if self.version != CGROUP_OBJECT_VERSION {
            return Err(CgroupControlError::UnsupportedVersion(self.version));
        }
        self.target
            .validate()
            .map_err(|error| CgroupControlError::InvalidRequest(error.to_string()))?;
        if let Some(policy) = &self.policy {
            policy.validate()?;
            if policy.registration_id != self.target.registration_id {
                return Err(CgroupControlError::InvalidRequest(
                    "policy registration and target mismatch".into(),
                ));
            }
            if policy.file_protection_policy.targets.iter().any(|target| {
                target.kind != FileProtectionTargetKind::ExactFile || !target.exclusions.is_empty()
            }) {
                return Err(CgroupControlError::InvalidRequest(
                    "object channel only supports exact files without exclusions".into(),
                ));
            }
        }
        Ok(())
    }

    /// 按类型化策略推导附件数量，客户端不额外声明原始 FD 值。
    pub fn fd_count(&self) -> usize {
        1 + self
            .policy
            .as_ref()
            .map_or(0, |policy| policy.file_protection_policy.targets.len())
    }
}
