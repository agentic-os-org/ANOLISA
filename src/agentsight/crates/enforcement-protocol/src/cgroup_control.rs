//! 可增量接入旧 UDS 的 cgroup 控制契约；对象传递和执行能力单独协商。

use serde::{Deserialize, Serialize};
use thiserror::Error;
use uuid::Uuid;

use crate::{
    CgroupRegistrationRequest, CgroupTarget, FILE_PROTECTION_POLICY_VERSION, FileProtectionPolicy,
    PolicyMode,
};

/// cgroup 子协议版本；外层仍使用 enforcement-protocol v5。
pub const CGROUP_CONTROL_VERSION: u16 = 2;

/// 独立子协议请求；旧服务端拒绝未知 cgroup 命令而不是回退 PID。
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CgroupRequest {
    /// 不支持的子协议版本在执行前拒绝。
    pub version: u16,
    /// 注册、查询、策略变更或撤销。
    pub operation: CgroupOperation,
}

/// cgroup 操作，不接受 PID 哨兵或远端自报 FD 数字。
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(
    tag = "command",
    content = "params",
    rename_all = "snake_case",
    deny_unknown_fields
)]
pub enum CgroupOperation {
    /// 查询接口和执行面能力，两者不混同。
    GetCapabilities,
    /// 目标描述须经受信对象核验才能成为有效登记。
    RegisterCgroupTarget(CgroupRegistrationRequest),
    /// 首次提交和完整替换使用相同命令，代际用于并发控制。
    ApplyCgroupFilePolicy(CgroupPolicyRequest),
    /// 返回指定绑定的实际状态。
    GetBinding {
        /// 稳定绑定 ID。
        binding_id: Uuid,
    },
    /// 对账全部授权范围内的 cgroup 绑定，不列入旧 PID 列表。
    ListBindings,
    /// 只撤销精确绑定和代际，不因连接断开撤销。
    DetachCgroupFilePolicy(CgroupDetachRequest),
    /// 活动策略存在时不得释放目标。
    ReleaseCgroupTarget {
        /// SecCore 登记的实例 ID。
        registration_id: Uuid,
    },
}

/// 策略请求只有业务路径语义，不声称已取得目标对象。
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CgroupPolicyRequest {
    /// 已受信登记的容器实例。
    pub registration_id: Uuid,
    /// 同一目标的稳定绑定 ID。
    pub binding_id: Uuid,
    /// 可选文件视图期望版本；缺省由可信提供者取得。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub file_view_generation: Option<u64>,
    /// 产品策略 ID。
    pub policy_id: String,
    /// 不可变策略版本；版本大小由 SecCore 管理。
    pub policy_revision: String,
    /// 首次为 0，其后为已确认的有效代际。
    pub expected_generation: u32,
    /// 首版只接受 enforce，不通过观察模式假装拒绝操作。
    pub policy_mode: PolicyMode,
    /// 复用结构化文件策略 schema，策略能力必须单独协商。
    pub file_protection_policy: FileProtectionPolicy,
}

/// 撤销必须匹配实例、绑定和代际，避免旧生命周期请求撤销新策略。
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CgroupDetachRequest {
    /// 容器登记 ID。
    pub registration_id: Uuid,
    /// 稳定绑定 ID。
    pub binding_id: Uuid,
    /// 明确的已提交代际。
    pub expected_generation: u32,
}

/// 能力缺省全关闭；接口可达不能代替内核拦截就绪。
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct CgroupCapabilities {
    /// 支持的 cgroup 子协议。
    pub version: u16,
    /// 已接入的层级；空数组表示没有执行支持。
    pub hierarchies: Vec<crate::CgroupHierarchy>,
    /// 受信目标对象接入已实现。
    pub target_registration: bool,
    /// 文件对象解析或交付已实现。
    pub file_resolution: bool,
    /// 实际内核拒绝链路已联通。
    pub kernel_enforcement: bool,
    /// 受信精确文件对象的普通删除保护；不隐含目录、读写或任意异步入口覆盖。
    pub exact_file_delete_protection: bool,
    /// 同挂载目录树删除保护，包含新目录项和已核验排除；不隐含目录读写能力。
    pub directory_tree_delete_protection: bool,
    /// 读保护已具备完整准入；没有此能力不得丢弃请求中的read位。
    pub file_read_protection: bool,
    /// 普通写保护已具备完整准入；没有此能力不得丢弃ordinary_write位。
    pub ordinary_write_protection: bool,
    /// 自动涵盖所有已有及后续后代。
    pub include_descendants: bool,
    /// 新建文件及排除项的完整目录树执行能力。
    pub directory_tree: bool,
    /// 服务退出和重启接管保证已验证。
    pub pinned_restart_recovery: bool,
    /// Sight持有进程仍存活时，enforcer工作进程重启可保留登记与执行状态；不是整个sidecar恢复。
    pub enforcer_restart_recovery: bool,
    /// 审计通道已实现且可用。
    pub audit_ready: bool,
    /// 不能取得能力的原因，不包装成默认成功。
    pub gaps: Vec<String>,
}

/// 明确区分登记、部分提交、完整执行、降级和撤销。
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CgroupBindingState {
    /// 只有目标登记，未提交策略。
    Registered,
    /// 部分规则已提交，不能承诺完整覆盖。
    CommittedPartial,
    /// 请求范围内的执行保证已满足。
    Enforced,
    /// 执行或覆盖保证退化。
    Degraded,
    /// 此版本已被新 Binding 替换，不再参与执行。
    Superseded,
    /// 激活记录明确撤销。
    Detached,
}

/// 控制面状态；不复用旧 PID Binding 类型。
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CgroupBindingStatus {
    /// 容器实例及根范围。
    pub target: CgroupTarget,
    /// 稳定绑定 ID。
    pub binding_id: Uuid,
    /// 产品策略 ID。
    pub policy_id: String,
    /// 当前策略版本。
    pub policy_revision: String,
    /// 被新版本替换时记录确切新ID，旧解绑不会改变它。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub superseded_by_binding_id: Option<Uuid>,
    /// 当前确定的代际，未提交时为 0。
    pub generation: u32,
    /// 实际阶段。
    pub state: CgroupBindingState,
    /// 激活记录已经提交。
    pub policy_committed: bool,
    /// 所需范围内的覆盖已核验，不仅是 map 写入成功。
    pub coverage_ready: bool,
    /// 审计可用性独立于执行。
    pub audit_ready: bool,
    /// 待满足或不支持的能力。
    pub gaps: Vec<String>,
}

/// cgroup 专属返回，不改变旧 Applied/Detached 语义。
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "response", content = "data", rename_all = "snake_case")]
pub enum CgroupResponse {
    /// 接口和实际执行能力。
    Capabilities(CgroupCapabilities),
    /// 核验成功的目标描述；不是策略生效确认。
    Registered(CgroupTarget),
    /// 提交后或查询时的实际状态。
    Binding(CgroupBindingStatus),
    /// 授权范围内的状态列表。
    Bindings(Vec<CgroupBindingStatus>),
    /// 已撤销绑定的终态。
    Detached(CgroupBindingStatus),
    /// 明确释放登记后的实例 ID。
    Released {
        /// 已释放的 ID。
        registration_id: Uuid,
    },
}

/// 子协议校验失败；不让错误载荷触发后端副作用。
#[derive(Debug, Error)]
pub enum CgroupControlError {
    /// 不支持的子协议版本。
    #[error("unsupported cgroup control version {0}")]
    UnsupportedVersion(u16),
    /// 身份或策略内容不合法。
    #[error("invalid cgroup request: {0}")]
    InvalidRequest(String),
}

impl CgroupRequest {
    /// 使用明确子协议版本构造请求。
    pub fn new(operation: CgroupOperation) -> Self {
        Self {
            version: CGROUP_CONTROL_VERSION,
            operation,
        }
    }

    /// 核验线协议边界；目标归属、路径解析和内核能力由后端核验。
    pub fn validate(&self) -> Result<(), CgroupControlError> {
        if self.version != CGROUP_CONTROL_VERSION {
            return Err(CgroupControlError::UnsupportedVersion(self.version));
        }
        match &self.operation {
            CgroupOperation::RegisterCgroupTarget(target) => target
                .validate()
                .map_err(|error| CgroupControlError::InvalidRequest(error.to_string())),
            CgroupOperation::ApplyCgroupFilePolicy(request) => request.validate(),
            CgroupOperation::DetachCgroupFilePolicy(request) => {
                validate_ids(&[request.registration_id, request.binding_id])?;
                if request.expected_generation == 0 {
                    return Err(invalid("detach requires a committed generation"));
                }
                Ok(())
            }
            CgroupOperation::GetBinding { binding_id } => validate_ids(&[*binding_id]),
            CgroupOperation::ReleaseCgroupTarget { registration_id } => {
                validate_ids(&[*registration_id])
            }
            CgroupOperation::GetCapabilities | CgroupOperation::ListBindings => Ok(()),
        }
    }
}

impl CgroupPolicyRequest {
    /// 仅核验请求格式；合法格式不代表支持对应策略能力。
    pub fn validate(&self) -> Result<(), CgroupControlError> {
        validate_ids(&[self.registration_id, self.binding_id])?;
        if self.file_view_generation == Some(0) {
            return Err(invalid("nonzero file view generation required"));
        }
        for text in [&self.policy_id, &self.policy_revision] {
            if text.trim().is_empty() || text.len() > 256 || text.chars().any(char::is_control) {
                return Err(invalid(
                    "policy identity must be nonblank, bounded and control-free",
                ));
            }
        }
        if self.policy_mode != PolicyMode::Enforce {
            return Err(invalid("enforce mode required"));
        }
        let policy = &self.file_protection_policy;
        if policy.version != FILE_PROTECTION_POLICY_VERSION {
            return Err(invalid("unsupported file policy schema"));
        }
        if policy.targets.is_empty() || policy.targets.len() > 64 {
            return Err(invalid("expected 1..=64 targets"));
        }
        for target in &policy.targets {
            validate_path(&target.path)?;
            if !(target.protections.read
                || target.protections.delete
                || target.protections.ordinary_write)
            {
                return Err(invalid("target requests no protections"));
            }
            if target.exclusions.len() > 64 {
                return Err(invalid("too many exclusions"));
            }
            for exclusion in &target.exclusions {
                validate_path(&exclusion.path)?;
            }
        }
        Ok(())
    }
}

fn validate_ids(ids: &[Uuid]) -> Result<(), CgroupControlError> {
    if ids.iter().any(Uuid::is_nil) {
        return Err(invalid("nonzero identity required"));
    }
    Ok(())
}
fn validate_path(path: &str) -> Result<(), CgroupControlError> {
    if !path.starts_with('/') || path.len() > 4096 || path.chars().any(char::is_control) {
        return Err(invalid("bounded absolute business path required"));
    }
    Ok(())
}
fn invalid(message: &str) -> CgroupControlError {
    CgroupControlError::InvalidRequest(message.into())
}
