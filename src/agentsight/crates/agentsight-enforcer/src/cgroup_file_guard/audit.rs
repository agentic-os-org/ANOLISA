//! 有界内核拒绝事件接收；不记录文件内容，不因审计故障改变拦截结果。
use super::{CgroupFileGuard, GuardError, bpf_error};
use libbpf_rs::{MapFlags, MapHandle, RingBuffer, RingBufferBuilder};
use std::sync::{Arc, Mutex};
use uuid::Uuid;

const BATCH_LIMIT: usize = 128;

/// 与内核80字节拒绝事件对应的已核验数据。
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct KernelAuditEvent {
    pub timestamp_ns: u64,
    pub cgroup_id: u64,
    pub inode: u64,
    pub pid_tgid: u64,
    pub transaction_id: Uuid,
    pub domain: u32,
    pub generation: u32,
    pub device: u32,
    pub object_generation: u32,
    pub operation: u32,
    pub error: u32,
    pub parent_identity: bool,
}

#[derive(Default)]
struct Inbox {
    events: Vec<KernelAuditEvent>,
    malformed: u64,
    processed: usize,
}

pub(super) struct AuditCollector {
    ring: RingBuffer<'static>,
    inbox: Arc<Mutex<Inbox>>,
}

pub(crate) struct AuditBatch {
    pub events: Vec<KernelAuditEvent>,
    pub kernel_dropped: u64,
    pub malformed: u64,
}

impl AuditCollector {
    pub(super) fn new(map: &MapHandle) -> Result<Self, GuardError> {
        let inbox = Arc::new(Mutex::new(Inbox::default()));
        let callback = inbox.clone();
        let mut builder = RingBufferBuilder::new();
        builder
            .add(map, move |bytes| {
                let Ok(mut inbox) = callback.lock() else {
                    return -libc::EIO;
                };
                inbox.processed += 1;
                match decode(bytes) {
                    Some(event) => inbox.events.push(event),
                    None => inbox.malformed = inbox.malformed.saturating_add(1),
                }
                // 最后一个事件已保存再停止，后续记录留在内核ring等待下轮，不无限消耗CPU。
                i32::from(inbox.processed >= BATCH_LIMIT)
            })
            .map_err(bpf_error)?;
        let ring = builder.build().map_err(bpf_error)?;
        Ok(Self { ring, inbox })
    }

    fn take(&self) -> Result<(Vec<KernelAuditEvent>, u64), GuardError> {
        {
            let mut inbox = self
                .inbox
                .lock()
                .map_err(|_| GuardError::Identity("audit inbox poisoned"))?;
            // 上轮传输错误后先交付已核验数据，避免重复消费使暂存集合超过预算。
            if !inbox.events.is_empty() {
                return Ok((std::mem::take(&mut inbox.events), inbox.malformed));
            }
            inbox.processed = 0;
        }
        self.ring.consume().map_err(bpf_error)?;
        let mut inbox = self
            .inbox
            .lock()
            .map_err(|_| GuardError::Identity("audit inbox poisoned"))?;
        Ok((std::mem::take(&mut inbox.events), inbox.malformed))
    }
}

impl CgroupFileGuard {
    /// 每轮最多128个事件；内核丢失与格式异常均独立报告，不以审计计数冒充执行错误。
    pub(crate) fn drain_audit(&self) -> Result<AuditBatch, GuardError> {
        let (events, malformed) = self.audit.take()?;
        let bytes = self
            .map("audit_dropped")?
            .lookup(&0_u32.to_ne_bytes(), MapFlags::ANY)
            .map_err(bpf_error)?
            .ok_or(GuardError::Identity("audit loss counter missing"))?;
        let value: [u8; 8] = bytes
            .try_into()
            .map_err(|_| GuardError::Identity("audit loss counter ABI mismatch"))?;
        Ok(AuditBatch {
            events,
            kernel_dropped: u64::from_ne_bytes(value),
            malformed,
        })
    }
}

fn decode(bytes: &[u8]) -> Option<KernelAuditEvent> {
    if bytes.len() != 80 {
        return None;
    }
    let word64 = |offset: usize| {
        let mut value = [0; 8];
        value.copy_from_slice(&bytes[offset..offset + 8]);
        u64::from_ne_bytes(value)
    };
    let word32 = |offset: usize| {
        let mut value = [0; 4];
        value.copy_from_slice(&bytes[offset..offset + 4]);
        u32::from_ne_bytes(value)
    };
    let timestamp_ns = word64(0);
    let cgroup_id = word64(8);
    let inode = word64(16);
    let pid_tgid = word64(24);
    let transaction_id = Uuid::from_slice(&bytes[32..48]).ok()?;
    let domain = word32(48);
    let generation = word32(52);
    let operation = word32(64);
    let error = word32(68);
    let parent = word32(72);
    if timestamp_ns == 0
        || cgroup_id == 0
        || inode == 0
        || pid_tgid == 0
        || transaction_id.is_nil()
        || !(1..=8).contains(&domain)
        || generation == 0
        || operation == 0
        || operation & !7 != 0
        || error != libc::EPERM as u32
        || parent > 1
        || word32(76) != 1
    {
        return None;
    }
    Some(KernelAuditEvent {
        timestamp_ns,
        cgroup_id,
        inode,
        pid_tgid,
        transaction_id,
        domain,
        generation,
        device: word32(56),
        object_generation: word32(60),
        operation,
        error,
        parent_identity: parent == 1,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn malformed_or_unknown_audit_abi_is_not_accepted() {
        assert!(decode(&[]).is_none());
        assert!(decode(&[0; 80]).is_none());
        let mut bytes = vec![0; 80];
        for offset in [0, 8, 16, 24] {
            bytes[offset..offset + 8].copy_from_slice(&1_u64.to_ne_bytes());
        }
        bytes[32..48].copy_from_slice(Uuid::new_v4().as_bytes());
        for offset in [48, 52, 64, 68, 76] {
            bytes[offset..offset + 4].copy_from_slice(&1_u32.to_ne_bytes());
        }
        assert!(decode(&bytes).is_some());
        bytes[64..68].copy_from_slice(&8_u32.to_ne_bytes());
        assert!(decode(&bytes).is_none());
    }
}
