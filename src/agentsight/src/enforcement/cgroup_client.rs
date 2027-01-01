//! cgroup 扩展复用旧 UDS 连接、NDJSON 和总截止时间，不混用旧 PID 请求。

use agentsight_enforcement_protocol::{
    CgroupCapabilities, CgroupOperation, CgroupRequest, CgroupResponse, Command, ResponseBody,
};

use super::{EnforcementClient, EnforcementError, unexpected};

impl EnforcementClient {
    /// 查询 cgroup 子协议和实际执行能力；接口接通不代表内核防护就绪。
    pub fn cgroup_capabilities(&self) -> Result<CgroupCapabilities, EnforcementError> {
        match self.cgroup(CgroupRequest::new(CgroupOperation::GetCapabilities))? {
            CgroupResponse::Capabilities(capabilities) => Ok(capabilities),
            response => Err(EnforcementError::UnexpectedResponse(format!(
                "cgroup capabilities returned {response:?}"
            ))),
        }
    }

    /// 发送 cgroup 控制请求；缺少对象传递或执行适配时返回明确远端错误。
    ///
    /// 不建立旧 required subscription，不以客户端断连触发策略回滚。
    pub fn cgroup(&self, request: CgroupRequest) -> Result<CgroupResponse, EnforcementError> {
        request
            .validate()
            .map_err(|error| EnforcementError::Remote {
                code: "invalid_request".into(),
                message: error.to_string(),
            })?;
        match self.call(Command::Cgroup(request))? {
            ResponseBody::Cgroup(response) => Ok(response),
            body => Err(unexpected("cgroup control", &body)),
        }
    }
}
