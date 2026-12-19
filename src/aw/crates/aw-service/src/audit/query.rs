//! Read private chains within a shared primary and shadow byte limit.

use super::Audit;
use crate::{rejected, Result};
use serde_json::{json, Value};
use std::{
    fs,
    io::{self, Write},
};

const MAX_AUDIT_QUERY_BYTES: u64 = 1024 * 1024;

// Compact serialization counts the exact bytes of canonical values without
// allocating a second document. Key ordering does not affect the byte count.
pub(crate) struct ByteBudget(pub(crate) u64);

impl Write for ByteBudget {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        self.0 = self
            .0
            .checked_sub(bytes.len() as u64)
            .ok_or_else(|| io::Error::other("audit byte limit"))?;
        Ok(bytes.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

impl ByteBudget {
    fn charge_chain(&mut self, records: &[Value]) -> io::Result<()> {
        for record in records {
            serde_json::to_writer(&mut *self, record)?;
            self.write_all(b"\n")?;
        }
        Ok(())
    }
}

impl Audit {
    pub(crate) fn read(&self, key: &str) -> Result<Value> {
        if key.len() != 64
            || !key
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        {
            return Err(rejected("invalid_audit_key"));
        }
        let journal = self
            .journal
            .lock()
            .map_err(|_| rejected("audit_unavailable"))?;
        // A well-formed key without a journal is an unknown handle, not a
        // service failure; every other stat error keeps propagating as one.
        let metadata = match fs::symlink_metadata(self.directory.join(format!("{key}.jsonl"))) {
            Ok(metadata) => metadata,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                return Err(rejected("unknown_audit_key"));
            }
            Err(error) => return Err(error.into()),
        };
        if !metadata.is_file() || metadata.len() > MAX_AUDIT_QUERY_BYTES {
            return Err(rejected("audit_query_limit"));
        }
        let records = journal
            .file
            .read(key)
            .map_err(|_| rejected("audit_invalid"))?;
        let mut budget = ByteBudget(MAX_AUDIT_QUERY_BYTES);
        budget
            .charge_chain(&records)
            .map_err(|_| rejected("audit_query_limit"))?;
        drop(journal);
        // Retained input may also include insignificant JSON whitespace.
        budget.0 = budget.0.min(MAX_AUDIT_QUERY_BYTES - metadata.len());
        let terminal = records
            .last()
            .is_some_and(|record| record["record"]["phase"] == "closed");
        let mut result = json!({"records": records, "terminal": terminal});
        if let Some(records) = self
            .shadow
            .read(key, budget.0)
            .filter(|records| budget.charge_chain(records).is_ok())
        {
            result["shadow_records"] = Value::Array(records);
        }
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use aw_core::ports::Journal;
    use std::{sync::mpsc, thread, time::Duration};

    #[test]
    fn query_observes_an_append_that_holds_the_journal_lock() {
        let dir = tempfile::tempdir().unwrap();
        let audit = Audit::new(&dir.path().join("audit")).unwrap();
        let key = "a".repeat(64);
        audit.claim(&key, json!({})).unwrap();
        thread::scope(|scope| {
            let mut journal = audit.hold_journal();
            let (started, ready) = mpsc::sync_channel(0);
            let reader = scope.spawn({
                let (audit, key) = (&audit, &key);
                move || {
                    started.send(()).unwrap();
                    audit.read(key)
                }
            });
            ready.recv_timeout(Duration::from_secs(2)).unwrap();
            journal
                .file
                .append(
                    &key,
                    &json!({"data":"x".repeat(MAX_AUDIT_QUERY_BYTES as usize)}),
                )
                .unwrap();
            drop(journal);
            assert!(
                matches!(reader.join().unwrap(), Err(crate::Error::Rejected(code)) if code == "audit_query_limit")
            );
        });
    }

    #[test]
    fn primary_and_shadow_share_the_exact_json_lines_budget() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("audit");
        let audit = Audit::new(&path).unwrap();
        let probe = "a".repeat(64);
        audit.claim(&probe, json!({"data":""})).unwrap();
        let overhead = fs::metadata(path.join(format!("{probe}.jsonl")))
            .unwrap()
            .len();
        audit.shadow.write(&probe, vec![json!({"phase":"shadow"})]);
        let shadow = fs::metadata(path.join("shadow").join(format!("{probe}.jsonl")))
            .unwrap()
            .len();
        for (letter, extra) in [("b", 0), ("c", 1)] {
            let key = letter.repeat(64);
            let padding = MAX_AUDIT_QUERY_BYTES - overhead - shadow + extra;
            audit
                .claim(&key, json!({"data":"x".repeat(padding as usize)}))
                .unwrap();
            audit.shadow.write(&key, vec![json!({"phase":"shadow"})]);
            let result = audit.read(&key).unwrap();
            assert_eq!(result["shadow_records"].is_array(), extra == 0);
            assert_eq!(result["records"].as_array().unwrap().len(), 1);
        }
    }
}
