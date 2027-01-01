use crate::audit::AuditEntry;
use crate::error::Result;
use crate::service::MemoryService;
use crate::snapshot::SnapshotInfo;

const TOOL: &str = "mem_snapshot_list";

fn response_bytes(svc: &MemoryService, infos: &[SnapshotInfo]) -> Result<u64> {
    serde_json::to_string_pretty(infos)
        .map(|response| response.len() as u64)
        .map_err(|error| {
            svc.audit_log(AuditEntry::new(TOOL).error(error.to_string()));
            crate::error::MemoryError::Json(error)
        })
}

/// Return all snapshots stored under `<mount>/.agentos/snapshots/`,
/// ordered oldest → newest.
pub fn snapshot_list(svc: &MemoryService) -> Result<Vec<SnapshotInfo>> {
    match crate::snapshot::list(&svc.mount) {
        Ok(infos) => {
            let bytes = response_bytes(svc, &infos)?;
            svc.audit_log(AuditEntry::new(TOOL).bytes(bytes));
            Ok(infos)
        }
        Err(e) => {
            svc.audit_log(AuditEntry::new(TOOL).error(e.to_string()));
            Err(e)
        }
    }
}
