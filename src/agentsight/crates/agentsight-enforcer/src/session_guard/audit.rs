//! 候选会话拒绝事件的有界读取；格式异常不能转换成授权成功。
use crate::session_control::failure;
use agentsight_enforcement_protocol::RemoteError;
use libbpf_rs::{MapHandle, RingBuffer, RingBufferBuilder};
use serde::Serialize;
use std::sync::{Arc, Mutex};

/// 内核记录拒绝时的实际身份/版本，不用最新策略补写旧事件。
#[derive(Clone, Debug, Serialize)]
pub struct SessionKernelAudit {
    /// BPF 单调时间。
    pub timestamp_ns: u64,
    /// 内核初始 namespace 的 pid_tgid，不用于对端授权。
    pub pid_tgid: u64,
    /// 实际目录项 inode。
    pub inode: u64,
    /// 拒绝时实际授权版本，缺失身份时可为 0。
    pub security_version: u64,
    /// 与原始会话身份对账的完整摘要。
    pub identity_digest: [u8; 32],
    /// 内核实例索引。
    pub instance: u32,
    /// cgroup 域索引。
    pub domain: u32,
    /// 操作位。
    pub operation: u32,
    /// 1缺身份、2失效/过期、3无权限、4深度、5身份读取、6边界移动。
    pub reason: u32,
    /// 1直接载体、2创建时继承，0未知。
    pub source: u32,
}
fn decode(data: &[u8]) -> Option<SessionKernelAudit> {
    if data.len() != 88 {
        return None;
    }
    let u64_at = |offset: usize| {
        let mut word = [0; 8];
        word.copy_from_slice(&data[offset..offset + 8]);
        u64::from_ne_bytes(word)
    };
    let u32_at = |offset: usize| {
        let mut word = [0; 4];
        word.copy_from_slice(&data[offset..offset + 4]);
        u32::from_ne_bytes(word)
    };
    Some(SessionKernelAudit {
        timestamp_ns: u64_at(0),
        pid_tgid: u64_at(8),
        inode: u64_at(16),
        security_version: u64_at(24),
        identity_digest: data[32..64].try_into().ok()?,
        instance: u32_at(64),
        domain: u32_at(68),
        operation: u32_at(72),
        reason: u32_at(76),
        source: u32_at(80),
    })
}
#[derive(Default)]
struct Inbox {
    events: Vec<SessionKernelAudit>,
    processed: usize,
    malformed: u64,
}
pub(super) struct SessionAuditCollector {
    ring: RingBuffer<'static>,
    inbox: Arc<Mutex<Inbox>>,
}
impl SessionAuditCollector {
    pub(super) fn new(map: &MapHandle) -> Result<Self, RemoteError> {
        let inbox = Arc::new(Mutex::new(Inbox::default()));
        let callback = inbox.clone();
        let mut builder = RingBufferBuilder::new();
        builder
            .add(map, move |bytes| {
                let Ok(mut state) = callback.lock() else {
                    return -libc::EIO;
                };
                state.processed += 1;
                match decode(bytes) {
                    Some(event) => state.events.push(event),
                    None => state.malformed = state.malformed.saturating_add(1),
                }
                i32::from(state.processed >= 128)
            })
            .map_err(|error| failure("unsupported_environment", error.to_string()))?;
        Ok(Self {
            ring: builder
                .build()
                .map_err(|error| failure("unsupported_environment", error.to_string()))?,
            inbox,
        })
    }
    pub(super) fn take(&self) -> Result<Vec<SessionKernelAudit>, RemoteError> {
        {
            let mut inbox = self
                .inbox
                .lock()
                .map_err(|_| failure("internal_error", "session audit poisoned"))?;
            if !inbox.events.is_empty() {
                return Ok(std::mem::take(&mut inbox.events));
            }
            inbox.processed = 0;
        }
        self.ring
            .consume()
            .map_err(|error| failure("internal_error", error.to_string()))?;
        let mut inbox = self
            .inbox
            .lock()
            .map_err(|_| failure("internal_error", "session audit poisoned"))?;
        if inbox.malformed != 0 {
            return Err(failure("internal_error", "malformed session audit event"));
        }
        Ok(std::mem::take(&mut inbox.events))
    }
}
