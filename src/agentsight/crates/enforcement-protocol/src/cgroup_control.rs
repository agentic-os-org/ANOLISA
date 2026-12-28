//! 可增量接入旧 UDS 的 cgroup 控制契约；对象传递和执行能力单独协商。

use serde::{Deserialize, Serialize};
use thiserror::Error;
use uuid::Uuid;

use crate::{
    CgroupRegistrationRequest, CgroupTarget, FILE_PROTECTION_POLICY_VERSION, FileProtectionPolicy,
    ObservedCgroupRegistrationRequest, ObservedCgroupTarget, PolicyMode,
};

/// 调用方明确选择的覆盖范围，不通过丢弃操作位降低完整策略的语义。
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CgroupCoverageMode {
    /// 原有完整范围；读写必须满足完整准入，否则拒绝。
    #[default]
    Full,
    /// 普通文件调用；不保证已有映射、全部异步入口或此前已授权的在途操作。
    FileSyscalls,
}

impl CgroupCoverageMode {
    fn is_full(&self) -> bool {
        *self == Self::Full
    }
}

/// 独立子协议请求；旧服务端拒绝未知 cgroup 命令而不是回退 PID。
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CgroupRequest {
    /// 注册、查询、策略变更或撤销；协议兼容性使用外层protocol_version。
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
    /// 会话扩展保留原容器策略的语义。
    Session(crate::SessionOperation),
    /// 目标描述须经受信对象核验才能成为有效登记。
    RegisterCgroupTarget(CgroupRegistrationRequest),
    /// 无挂载声明须经部署侧内核核验；不回退到目录登记。
    RegisterObservedCgroupTarget(ObservedCgroupRegistrationRequest),
    /// 首次提交和完整替换使用相同命令，代际用于并发控制。
    ApplyCgroupFilePolicy(CgroupPolicyRequest),
    /// 返回指定绑定的实际状态。
    GetBinding {
        /// 稳定绑定 ID。
        binding_id: Uuid,
    },
    /// 对账全部授权范围内的 cgroup 绑定，不列入旧 PID 列表。
    ListBindings,
    /// 查询有界拒绝审计；授权与控制接口相同，不修改绑定或隐式确认历史完整。
    GetCgroupAudit {
        /// 上次已消费的序号，0表示从保留记录开始，过旧时返回history_lost。
        after_sequence: u64,
        /// 每页1..64个事件，未返回的事件通过next_sequence续读。
        limit: u32,
    },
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
    /// 覆盖范围必须显式选择；缺省保持原完整模式。
    #[serde(default, skip_serializing_if = "CgroupCoverageMode::is_full")]
    pub coverage_mode: CgroupCoverageMode,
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

/// cgroup文件操作能力；与PID能力分开，不将普通调用承诺为完整映射覆盖。
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct CgroupFileCapabilities {
    /// 在coverage_modes所列范围内支持内容读取保护。
    pub read: bool,
    /// 在coverage_modes所列范围内支持普通写入、追加和截断保护。
    pub write: bool,
    /// 支持删除保护；精确文件/目录树仍核验各自能力字段。
    pub delete: bool,
    /// 读写共同支持的覆盖模式；仅删除不受此列表约束，可沿用full默认值。
    pub coverage_modes: Vec<CgroupCoverageMode>,
}

/// 能力缺省全关闭；接口可达不能代替内核拦截就绪。
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct CgroupCapabilities {
    /// cgroup操作及其覆盖范围，不能由PID health能力推断。
    pub cgroup: CgroupFileCapabilities,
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
pub struct CgroupBindingStatus<T = CgroupTarget> {
    /// 已核验的目标及根范围。
    pub target: T,
    /// 稳定绑定 ID。
    pub binding_id: Uuid,
    /// 产品策略 ID。
    pub policy_id: String,
    /// 当前策略版本。
    pub policy_revision: String,
    /// READY只适用于本范围；旧响应缺省保持full。
    #[serde(default, skip_serializing_if = "CgroupCoverageMode::is_full")]
    pub coverage_mode: CgroupCoverageMode,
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

/// 一次内核拒绝及精确关联的绑定版本；不含文件内容或不可信路径字符串。
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CgroupAuditEvent {
    /// 持有者生命期内单调序号，不跨整个sidecar重启承诺恢复。
    pub sequence: u64,
    /// 登记实例。
    pub registration_id: Uuid,
    /// 拒绝时实际活动的Binding，包括随后被替换的旧版本。
    pub binding_id: Uuid,
    /// 对应业务策略。
    pub policy_id: String,
    /// 不可变策略版本。
    pub policy_revision: String,
    /// 拒绝时的内核代际。
    pub generation: u32,
    /// 内核monotonic纳秒时间，十进制字符串避免JSON数值精度损失。
    pub timestamp_ns: String,
    /// 实际匹配根的完整ID。
    pub cgroup_id: crate::CgroupId,
    /// 实际对象inode，十进制字符串。
    pub inode: String,
    /// 内核编码设备号。
    pub device: u32,
    /// 对象分配代际。
    pub object_generation: u32,
    /// 内核初始PID namespace中的进程号，不作为调用者认证依据。
    pub kernel_pid: u32,
    /// 内核初始PID namespace中的线程号。
    pub kernel_tid: u32,
    /// 被检查操作位：read=1、write=2、delete=4，可组合。
    pub operation: u32,
    /// 内核拒绝errno；本版记录Sight的EPERM拒绝。
    pub error: u32,
    /// 新目录项尚无inode时，记录的是父目录身份而非新文件身份。
    pub parent_identity: bool,
}

/// 有界审计查询；历史淘汰和内核丢失必须显式展示。
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CgroupAuditPage {
    /// 按持有者接收序号排列的事件。
    pub events: Vec<CgroupAuditEvent>,
    /// 续读游标；空页保持请求游标。
    pub next_sequence: u64,
    /// 当前最早保留的事件序号，空缓存为最新序号+1。
    pub oldest_sequence: u64,
    /// 请求游标落在已淘汰历史之前，不保证历史完整。
    pub history_lost: bool,
    /// 内核事件缺失的累计计数，非零时audit_ready=false。
    pub kernel_dropped: u64,
    /// 格式、版本关联或通道读取错误的累计计数。
    pub malformed_events: u64,
}

/// cgroup 专属返回，不改变旧 Applied/Detached 语义。
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "response", content = "data", rename_all = "snake_case")]
pub enum CgroupResponse {
    /// 接口和实际执行能力。
    Capabilities(CgroupCapabilities),
    /// 会话状态与容器状态独立。
    Session(crate::SessionResponse),
    /// 核验成功的目标描述；不是策略生效确认。
    Registered(CgroupTarget),
    /// 提交后或查询时的实际状态。
    Binding(CgroupBindingStatus),
    /// 授权范围内的状态列表。
    Bindings(Vec<CgroupBindingStatus>),
    /// 已撤销绑定的终态。
    Detached(CgroupBindingStatus),
    /// 拒绝审计分页结果，不能作为完整操作审计或永久存档。
    Audit(CgroupAuditPage),
    /// 明确释放登记后的实例 ID。
    Released {
        /// 已释放的 ID。
        registration_id: Uuid,
    },
    /// 同一响应封装下的无挂载目标；先尝试解码原响应。
    #[serde(untagged)]
    Observed(ObservedCgroupResponse),
}

/// 无挂载部署的登记与状态，沿用响应标签但使用独立目标结构。
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "response", content = "data", rename_all = "snake_case")]
pub enum ObservedCgroupResponse {
    /// 目标登记已核验，不代表策略激活。
    Registered(ObservedCgroupTarget),
    /// 策略提交或查询结果。
    Binding(CgroupBindingStatus<ObservedCgroupTarget>),
    /// 同一无挂载部署的绑定；空列表使用原响应。
    Bindings(Vec<CgroupBindingStatus<ObservedCgroupTarget>>),
    /// 已撤销绑定的终态。
    Detached(CgroupBindingStatus<ObservedCgroupTarget>),
}

/// 子协议校验失败；不让错误载荷触发后端副作用。
#[derive(Debug, Error)]
pub enum CgroupControlError {
    /// 专用对象传输的版本不支持；普通cgroup控制请求不另设版本字段。
    #[error("unsupported cgroup object version {0}")]
    UnsupportedVersion(u16),
    /// 身份或策略内容不合法。
    #[error("invalid cgroup request: {0}")]
    InvalidRequest(String),
}

impl CgroupRequest {
    /// 构造独立cgroup操作；外层Request负责协议版本。
    pub fn new(operation: CgroupOperation) -> Self {
        Self { operation }
    }

    /// 核验线协议边界；目标归属、路径解析和内核能力由后端核验。
    pub fn validate(&self) -> Result<(), CgroupControlError> {
        match &self.operation {
            CgroupOperation::Session(operation) => operation.validate(),
            CgroupOperation::RegisterCgroupTarget(target) => target
                .validate()
                .map_err(|error| CgroupControlError::InvalidRequest(error.to_string())),
            CgroupOperation::RegisterObservedCgroupTarget(target) => target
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
            CgroupOperation::GetCgroupAudit { limit, .. } => {
                if !(1..=64).contains(limit) {
                    return Err(invalid("audit page limit must be 1..64"));
                }
                Ok(())
            }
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
        validate_file_policy(&self.file_protection_policy, false)
    }
}

pub(crate) fn validate_file_policy(
    policy: &crate::FileProtectionPolicy,
    allow_empty: bool,
) -> Result<(), CgroupControlError> {
    if policy.version != FILE_PROTECTION_POLICY_VERSION {
        return Err(invalid("unsupported file policy schema"));
    }
    if !allow_empty && policy.targets.is_empty() {
        return Err(invalid("expected 1..=64 targets"));
    }
    if policy.targets.len() > 64 {
        return Err(invalid("expected at most 64 targets"));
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
