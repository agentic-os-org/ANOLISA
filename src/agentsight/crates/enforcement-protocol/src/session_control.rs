//! 候选会话控制契约；复用 cgroup UDS，不把身份载体或普通文件调用称为完整隔离。

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use uuid::Uuid;

use crate::{CgroupControlError, CgroupCoverageMode};

/// Version 3 uses one session key; version 2 markers are not interchangeable.
pub const SESSION_CARRIER_ABI: u32 = 3;
/// 每实例载体行数；冲突拒绝执行，不覆盖其他线程。
pub const SESSION_CARRIER_ROWS: u32 = 1024;
/// 每行字节数，内核和写入者必须使用相同布局。
pub const SESSION_CARRIER_STRIDE: u32 = 64;
/// 一个执行核心的实例上限。
pub const MAX_SESSION_INSTANCES: usize = 64;
/// 包含撤销/失败记录，不能驱逐活动授权腾出空间。
pub const MAX_SESSION_RECORDS: usize = 256;
/// 每实例授权记录上限。
pub const MAX_INSTANCE_SESSIONS: usize = 64;
/// 会话请求元数据累计上限。
pub const MAX_SESSION_METADATA: usize = 512 * 1024;

/// Dispatch supplies a new key for each session lifetime, including recreation.
#[derive(Clone, Debug, Eq, PartialEq, Hash, Serialize, Deserialize)]
#[serde(transparent)]
pub struct SessionKey(pub String);

impl SessionKey {
    /// Check the exact key without normalizing or truncating it.
    pub fn validate(&self) -> Result<(), CgroupControlError> {
        let text = &self.0;
        if text.trim().is_empty() || text.len() > 256 || text.chars().any(char::is_control) {
            return Err(invalid("bounded nonblank session key required"));
        }
        Ok(())
    }

    /// Encode the same key on the control and marker paths.
    pub fn digest(&self) -> Result<[u8; 32], CgroupControlError> {
        self.validate()?;
        let mut hash = Sha256::new();
        hash.update(b"agentsight/session-carrier/v3\0");
        hash.update(self.0.as_bytes());
        Ok(hash.finalize().into())
    }
}

/// 会话授权的有效期模式；漏填截止时间不能升级为长期授权。
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SessionLifetime {
    /// 有限期限。
    #[default]
    Deadline,
    /// 实例最后一个线程退出时失效。
    Instance,
}

impl SessionLifetime {
    fn is_deadline(&self) -> bool {
        *self == Self::Deadline
    }
}

/// 单会话独立更新；容器 Binding 不参与会话 CAS。
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SessionPolicyRequest {
    /// 单 Runtime 的容器登记句柄。
    pub registration_id: Uuid,
    /// The immutable key shared by dispatch and policy submission.
    pub session_key: SessionKey,
    /// 同一身份的稳定授权 ID，不跨实例/身份复用。
    pub authorization_id: Uuid,
    /// 首次 0，更新使用最后查询到的版本。
    pub expected_version: u64,
    /// 单调递增的安全版本，不使用任意 policy_revision 字符串比较。
    pub security_version: u64,
    /// 期限模式；默认仍要求显式截止时间。
    #[serde(default, skip_serializing_if = "SessionLifetime::is_deadline")]
    pub lifetime: SessionLifetime,
    /// 有限期限的绝对 Unix 毫秒；随实例有效时省略。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub valid_until_ms: Option<u64>,
    /// The complete deny policy; omission or empty targets clears session denies.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub file_protection_policy: Option<crate::FileProtectionPolicy>,
    /// 当前只接受显式 file_syscalls；不自动降级 full。
    pub coverage_mode: CgroupCoverageMode,
}
impl SessionPolicyRequest {
    /// 仅校验类型与内容，不代表真实对象和内核执行已就绪。
    pub fn validate(&self) -> Result<(), CgroupControlError> {
        ids(&[self.registration_id, self.authorization_id])?;
        self.session_key.validate()?;
        match (self.lifetime, self.valid_until_ms) {
            (SessionLifetime::Deadline, Some(until)) if until > 0 => {}
            (SessionLifetime::Instance, None) => {}
            _ => {
                return Err(invalid(
                    "deadline lifetime requires a positive deadline; instance lifetime forbids one",
                ));
            }
        }
        if let Some(policy) = &self.file_protection_policy {
            crate::cgroup_control::validate_file_policy(policy, true)?;
        }
        if self.security_version == 0
            || self.security_version <= self.expected_version
            || self.coverage_mode != CgroupCoverageMode::FileSyscalls
        {
            return Err(invalid(
                "explicit file_syscalls and increasing version required",
            ));
        }
        Ok(())
    }
}

/// 候选新操作，不改已有 PID/cgroup 操作的载荷和默认值。
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(
    tag = "command",
    content = "params",
    rename_all = "snake_case",
    deny_unknown_fields
)]
pub enum SessionOperation {
    /// 查询真实可用能力；默认全关闭。
    GetCapabilities,
    /// 只引用可信对象库中的实例键，不能提交 PID 或任意宿主路径。
    RegisterInstance {
        /// 对象库中的容器登记。
        registration_id: Uuid,
        /// 由可信启动器配置的实例对象键。
        instance_key: Uuid,
    },
    /// 安装或完整替换单会话授权。
    Apply(SessionPolicyRequest),
    /// 有界拒绝审计分页，不表示全部允许操作或永久历史。
    GetAudit {
        /// 首次 0，随后使用回执的续读游标。
        after_sequence: u64,
        /// 每页 1..64 个事件。
        limit: u32,
    },
    /// 查询真实状态，包含失败和撤销记录。
    Get {
        /// 稳定授权 ID。
        authorization_id: Uuid,
    },
    /// 有界返回实例的全部会话状态，不静默截断。
    List {
        /// 单 Runtime 的容器登记句柄。
        registration_id: Uuid,
    },
    /// 失效后仍保留身份，不退回无会话基线。
    Revoke {
        /// 稳定授权 ID。
        authorization_id: Uuid,
        /// 必须匹配最后确认的版本。
        expected_version: u64,
    },
}
impl SessionOperation {
    /// 普通控制端不能以裸 PID、FD 数字或未知字段冒充可信实例。
    pub fn validate(&self) -> Result<(), CgroupControlError> {
        match self {
            Self::GetCapabilities => Ok(()),
            Self::GetAudit { limit, .. } => {
                if !(1..=64).contains(limit) {
                    return Err(invalid("session audit limit must be 1..64"));
                }
                Ok(())
            }
            Self::RegisterInstance {
                registration_id,
                instance_key,
            } => ids(&[*registration_id, *instance_key]),
            Self::Apply(request) => request.validate(),
            Self::Get { authorization_id } => ids(&[*authorization_id]),
            Self::List { registration_id } => ids(&[*registration_id]),
            Self::Revoke {
                authorization_id,
                expected_version,
            } => {
                ids(&[*authorization_id])?;
                if *expected_version == 0 {
                    return Err(invalid("committed session version required"));
                }
                Ok(())
            }
        }
    }
}

/// 执行能力不等于候选协议已经被 AW/SecCore 接入。
#[derive(Clone, Debug, Default, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SessionCapabilities {
    /// 线程载体的候选格式。
    pub carrier_abi: u32,
    /// 直接会话身份判权链路是否可用。
    pub file_syscalls: bool,
    /// Shell 首次 I/O 前的可信继承是否可用。
    pub shell_inheritance: bool,
    /// 必须通过真实交付和执行验证的缺口。
    pub gaps: Vec<String>,
}

/// 明确区分准备、执行、失效和未知覆盖。
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SessionPolicyState {
    /// 规则存在且实例和载体已核验。
    Enforced,
    /// 更新失败已使旧权限失效，不能继续使用旧宽权限。
    Blocked,
    /// 显式撤权终态。
    Revoked,
    /// 执行端期限已到。
    Expired,
    /// 实例或覆盖条件不满足。
    Degraded,
}

/// 单会话回执；基线和其他会话不随该状态变化。
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SessionPolicyStatus {
    /// 原样返回请求，调用方可直接核对授权内容。
    pub request: SessionPolicyRequest,
    /// 执行端固定截止时间，不在重试时延长。
    pub deadline_ns: Option<String>,
    /// 最新真实阶段。
    pub state: SessionPolicyState,
    /// 规则已提交，不代表载体交付或覆盖完整。
    pub policy_committed: bool,
    /// 所需实例/载体及普通文件执行条件成立。
    pub coverage_ready: bool,
    /// 未验证或不支持的入口。
    pub gaps: Vec<String>,
}

/// Readiness of the Runtime bound to the container registration.
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SessionInstanceStatus {
    /// 父容器登记。
    pub registration_id: Uuid,
    /// 可信对象键。
    pub instance_key: Uuid,
    /// 内核实例核验及载体交付是否完成。
    pub coverage_ready: bool,
    /// 候选线程表格式。
    pub carrier_abi: u32,
}

/// 一次真实拒绝，身份未知时保留未知，不从最新策略补造授权。
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SessionAuditEvent {
    /// 持有者生命期内递增序号。
    pub sequence: u64,
    /// Container registration of the verified Runtime, if known.
    pub registration_id: Option<Uuid>,
    /// 对应稳定授权；未安装的身份没有授权 ID。
    pub authorization_id: Option<Uuid>,
    /// 原始业务身份；缺少可靠关联时为空。
    pub session_key: Option<SessionKey>,
    /// 内核读到的完整身份摘要。
    pub identity_digest: [u8; 32],
    /// 拒绝时版本，不用最新版本替换。
    pub security_version: u64,
    /// BPF 单调纳秒，字符串避免数值精度损失。
    pub timestamp_ns: String,
    /// 初始 namespace PID，不作为调用者鉴权。
    pub kernel_pid: u32,
    /// 初始 namespace TID。
    pub kernel_tid: u32,
    /// 被拒绝的操作位。
    pub operation: u32,
    /// 1缺身份、2失效、3无权限、4深度、5读取失败、6边界移动。
    pub reason: u32,
    /// 0未知、1直接标记、2继承。
    pub source: u32,
}

/// 会话审计有界分页；覆盖缺口与执行状态分开。
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SessionAuditPage {
    /// 当前页真实拒绝。
    pub events: Vec<SessionAuditEvent>,
    /// 下次续读位置，空页保持原游标。
    pub next_sequence: u64,
    /// 最近缓存最早序号。
    pub oldest_sequence: u64,
    /// 游标落在已淘汰的历史前。
    pub history_lost: bool,
    /// 内核身份、继承或 ring 丢失计数；不只是审计丢失。
    pub kernel_errors: u64,
    /// 格式或读取失败计数。
    pub read_errors: u64,
    /// 当前有界通道正常，不承诺永久或无丢失历史。
    pub audit_ready: bool,
}

/// 新操作的独立返回类型，不扩展旧 BindingStatus 的必填字段。
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(tag = "response", content = "data", rename_all = "snake_case")]
pub enum SessionResponse {
    /// 实际执行能力。
    Capabilities(SessionCapabilities),
    /// 实例登记不等于会话授权。
    Instance(SessionInstanceStatus),
    /// 单会话状态。
    Policy(SessionPolicyStatus),
    /// 实例内的完整状态列表。
    Policies(Vec<SessionPolicyStatus>),
    /// 有界拒绝审计页。
    Audit(SessionAuditPage),
}

fn ids(values: &[Uuid]) -> Result<(), CgroupControlError> {
    if values.iter().any(Uuid::is_nil) {
        Err(invalid("nonzero identity required"))
    } else {
        Ok(())
    }
}
fn invalid(message: &str) -> CgroupControlError {
    CgroupControlError::InvalidRequest(message.into())
}
