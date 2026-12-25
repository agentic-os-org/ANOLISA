//! 容器 cgroup 文件策略的身份契约；不使用 PID 哨兵代替受信登记。

use serde::{Deserialize, Serialize};
use thiserror::Error;
use uuid::Uuid;

/// 已登记的层级类型；不允许把 v2 身份解释为 v1 memory 控制器。
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CgroupHierarchy {
    /// 首阶段使用 v1 memory 层级识别执行者。
    V1Memory,
    /// cgroup v2 的统一层级，与 v1 memory 身份不混用。
    V2Unified,
}

/// 普通控制注册仅携带对象身份，实际目录与容器归属由可信接入端核验。
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CgroupRegistrationRequest {
    /// 业务所在内核实例。
    pub kernel_boot_id: Uuid,
    /// 对象所属层级。
    pub hierarchy: CgroupHierarchy,
    /// 完整内核对象 ID。
    pub cgroup_id: CgroupId,
    /// 可选期望层级；省略时由 Sight 读取，不能以零代替未知。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub root_level: Option<u32>,
}

impl CgroupRegistrationRequest {
    /// 格式合法不替代可信对象核验。
    pub fn validate(&self) -> Result<(), CgroupValidationError> {
        if self.kernel_boot_id.is_nil() {
            return Err(CgroupValidationError::MissingIdentity);
        }
        if let Some(level) = self.root_level
            && !(1..4096).contains(&level)
        {
            return Err(CgroupValidationError::UnsupportedDepth(level));
        }
        Ok(())
    }
}

impl From<&CgroupTarget> for CgroupRegistrationRequest {
    fn from(target: &CgroupTarget) -> Self {
        Self {
            kernel_boot_id: target.kernel_boot_id,
            hierarchy: target.hierarchy,
            cgroup_id: target.cgroup_id,
            root_level: Some(target.root_level),
        }
    }
}

/// 不依赖目录句柄的登记声明；格式校验不是内核对象证明。
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ObservedCgroupRegistrationRequest {
    /// 业务所在内核的启动标识。
    pub kernel_boot_id: Uuid,
    /// 观测目标时实际使用的控制器层级。
    pub hierarchy: CgroupHierarchy,
    /// 业务根对象的完整内核标识。
    pub cgroup_id: CgroupId,
    /// 与 ID 在同一次内核观测中取得的实际深度。
    pub root_level: u32,
    /// 仅用于部署相关的归属校验，不参与内核匹配。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub additional_attributes: Option<CgroupAdditionalAttributes>,
}

impl ObservedCgroupRegistrationRequest {
    /// 核验通用格式；由部署模式决定是否必须提供 Kubernetes 属性。
    pub fn validate(&self) -> Result<(), CgroupValidationError> {
        CgroupRegistrationRequest {
            kernel_boot_id: self.kernel_boot_id,
            hierarchy: self.hierarchy,
            cgroup_id: self.cgroup_id,
            root_level: Some(self.root_level),
        }
        .validate()?;
        if let Some(attributes) = &self.additional_attributes {
            attributes.kubernetes.validate()?;
        }
        Ok(())
    }

    /// Kubernetes 部署不能将缺少归属信息的请求降级为通用登记。
    pub fn kubernetes_identity(&self) -> Result<&KubernetesCgroupIdentity, CgroupValidationError> {
        self.validate()?;
        self.additional_attributes
            .as_ref()
            .map(|attributes| &attributes.kubernetes)
            .ok_or(CgroupValidationError::MissingKubernetesIdentity)
    }
}

/// 特定部署为核验目标提供的扩展属性。
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CgroupAdditionalAttributes {
    /// Kubernetes 实例归属；非 Kubernetes 调用省略整个扩展对象。
    pub kubernetes: KubernetesCgroupIdentity,
}

/// Kubernetes 实例身份不会代替对 cgroup 本身的存活核验。
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct KubernetesCgroupIdentity {
    /// Pod 实例标识，不能用同名 Pod 替代。
    pub pod_uid: Uuid,
    /// 包含运行时前缀的完整容器实例标识。
    pub container_id: String,
    /// Optional logical container name, resolved by the trusted caller for this instance.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub container_name: Option<String>,
}

impl KubernetesCgroupIdentity {
    /// Checks that a logical container name is a Kubernetes DNS label.
    pub fn valid_container_name(name: &str) -> bool {
        let bytes = name.as_bytes();
        let alphanumeric = |byte: &u8| byte.is_ascii_lowercase() || byte.is_ascii_digit();
        bytes.len() <= 63
            && bytes.first().is_some_and(alphanumeric)
            && bytes.last().is_some_and(alphanumeric)
            && bytes.iter().all(|byte| alphanumeric(byte) || *byte == b'-')
    }

    fn validate(&self) -> Result<(), CgroupValidationError> {
        if self.pod_uid.is_nil() {
            return Err(CgroupValidationError::MissingIdentity);
        }
        let (runtime, instance) = self
            .container_id
            .split_once("://")
            .ok_or(CgroupValidationError::InvalidContainer)?;
        if runtime.is_empty()
            || instance.is_empty()
            || self.container_id.len() > 256
            || self
                .container_id
                .chars()
                .any(|ch| ch.is_whitespace() || ch.is_control())
        {
            return Err(CgroupValidationError::InvalidContainer);
        }
        if self
            .container_name
            .as_deref()
            .is_some_and(|name| !Self::valid_container_name(name))
        {
            return Err(CgroupValidationError::InvalidContainerName);
        }
        Ok(())
    }
}

/// 无挂载路径的登记结果，也用于后续策略状态的目标字段。
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ObservedCgroupTarget {
    /// 由 Sight 签发的登记标识。
    pub registration_id: Uuid,
    /// 已核验的内核启动标识。
    pub kernel_boot_id: Uuid,
    /// 已核验的控制器层级。
    pub hierarchy: CgroupHierarchy,
    /// 已核验的根对象标识。
    pub cgroup_id: CgroupId,
    /// 已核验的根深度。
    pub root_level: u32,
    /// 根下已有和未来的后代都纳入范围。
    pub include_descendants: bool,
    /// 已绑定的可信文件视图代际。
    pub file_view_generation: u64,
    /// 经过归属校验的部署属性。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub additional_attributes: Option<CgroupAdditionalAttributes>,
}

impl ObservedCgroupTarget {
    /// 核验返回字段的约束，不替代接收端对请求和回包的比对。
    pub fn validate(&self) -> Result<(), CgroupValidationError> {
        if self.registration_id.is_nil() {
            return Err(CgroupValidationError::MissingIdentity);
        }
        if !self.include_descendants {
            return Err(CgroupValidationError::SubtreeRequired);
        }
        if self.file_view_generation == 0 {
            return Err(CgroupValidationError::MissingFileView);
        }
        ObservedCgroupRegistrationRequest {
            kernel_boot_id: self.kernel_boot_id,
            hierarchy: self.hierarchy,
            cgroup_id: self.cgroup_id,
            root_level: self.root_level,
            additional_attributes: self.additional_attributes.clone(),
        }
        .validate()
    }
}

/// 完整内核 cgroup ID；JSON 使用十进制字符串避免客户端数值精度丢失。
#[derive(Clone, Copy, Debug, Eq, Hash, PartialEq)]
pub struct CgroupId(u64);

impl CgroupId {
    /// 拒绝空身份；对象归属和生命周期由受信注册层核验。
    pub fn new(value: u64) -> Result<Self, CgroupValidationError> {
        if value == 0 {
            return Err(CgroupValidationError::InvalidId);
        }
        Ok(Self(value))
    }

    /// 提供给内核 map 的完整值。
    pub const fn get(self) -> u64 {
        self.0
    }
}

impl Serialize for CgroupId {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(&self.0.to_string())
    }
}

impl<'de> Deserialize<'de> for CgroupId {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let value = String::deserialize(deserializer)?;
        if value.is_empty()
            || !value.bytes().all(|byte| byte.is_ascii_digit())
            || (value.len() > 1 && value.starts_with('0'))
        {
            return Err(serde::de::Error::custom(
                "cgroup ID must be a canonical decimal string",
            ));
        }
        let value = value.parse::<u64>().map_err(serde::de::Error::custom)?;
        Self::new(value).map_err(serde::de::Error::custom)
    }
}

/// 与平台受信登记相对应的目标，不把裸 ID 当作持久身份。
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CgroupTarget {
    /// 平台受信提供者建立的登记，不由普通策略调用方自行创建。
    pub registration_id: Uuid,
    /// 业务实际所在内核的 boot ID，包括独立 VM 沙箱内核。
    pub kernel_boot_id: Uuid,
    /// Pod 实例标识而不是可重用的名称。
    pub pod_uid: Uuid,
    /// 运行时容器实例标识。
    pub container_id: String,
    /// 必须与内核读取的控制器层级一致。
    pub hierarchy: CgroupHierarchy,
    /// 当前容器实例的完整 cgroup ID。
    pub cgroup_id: CgroupId,
    /// 首阶段必须包含完整的已登记容器子树。
    pub include_descendants: bool,
    /// 容器根在完整 memory 层级中的层数；接入方提供，执行面复核。
    pub root_level: u32,
    /// 文件视图变更后必须重新解析目标并登记新代际。
    pub file_view_generation: u64,
}

impl CgroupTarget {
    /// 校验线协议边界；不替代对实际内核对象和受信提供者的核验。
    pub fn validate(&self) -> Result<(), CgroupValidationError> {
        if self.registration_id.is_nil() || self.kernel_boot_id.is_nil() || self.pod_uid.is_nil() {
            return Err(CgroupValidationError::MissingIdentity);
        }
        if self.container_id.trim().is_empty()
            || self.container_id.len() > 256
            || self
                .container_id
                .bytes()
                .any(|byte| byte.is_ascii_control())
        {
            return Err(CgroupValidationError::InvalidContainer);
        }
        if !self.include_descendants {
            return Err(CgroupValidationError::SubtreeRequired);
        }
        if !(1..4096).contains(&self.root_level) {
            return Err(CgroupValidationError::UnsupportedDepth(self.root_level));
        }
        if self.file_view_generation == 0 {
            return Err(CgroupValidationError::MissingFileView);
        }
        Ok(())
    }
}

/// 身份契约校验错误，不伪装为陈旧 PID 或内核已成功绑定。
#[derive(Clone, Debug, Eq, PartialEq, Error)]
pub enum CgroupValidationError {
    /// 内核 ID 必须非零。
    #[error("cgroup ID must be nonzero")]
    InvalidId,
    /// 身份必须完整。
    #[error("cgroup target identity is incomplete")]
    MissingIdentity,
    /// Kubernetes 部署要求显式提交容器归属。
    #[error("Kubernetes target attributes required")]
    MissingKubernetesIdentity,
    /// 容器实例必须可验证。
    #[error("container instance ID is invalid")]
    InvalidContainer,
    /// The provided logical name is not a Kubernetes container name.
    #[error("Kubernetes container name is invalid")]
    InvalidContainerName,
    /// 不静默缩小为只保护根 cgroup。
    #[error("cgroup file protection requires descendant coverage")]
    SubtreeRequired,
    /// 不支持的层级不能进入保护就绪状态。
    #[error("unsupported cgroup root level {0}; expected 1..4096")]
    UnsupportedDepth(u32),
    /// 文件视图未登记。
    #[error("file view generation must be nonzero")]
    MissingFileView,
}

#[cfg(test)]
#[path = "cgroup_tests.rs"]
mod tests;
