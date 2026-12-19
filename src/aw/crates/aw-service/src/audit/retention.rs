//! Retain released chains in release order under the primary journal lock.

use super::{shadow, Audit};
use crate::{rejected, Result};
use aw_core::{
    journal::{
        reader::{self, JournalReader},
        FileJournal,
    },
    ports::{Journal as _, JournalError},
};
use serde_json::Value;
use std::{
    collections::{HashSet, VecDeque},
    fs, io,
    os::unix::fs::MetadataExt,
    path::Path,
    sync::{atomic::Ordering, Arc},
};

// Leave room below the reader's inventory limit for live events and receipts.
pub(super) const MAX_RETAINED: usize = 4_096;

pub(crate) struct Journal {
    pub(super) file: FileJournal,
    reader: Arc<JournalReader>,
    active_keys: HashSet<String>,
    lifecycle_keys: HashSet<String>,
    retired: VecDeque<String>,
    max_retained: usize,
}

impl Journal {
    pub(super) fn open(
        directory: &Path,
        file: FileJournal,
        max_retained: usize,
    ) -> Result<(Self, shadow::Journal)> {
        let directory = std::path::absolute(directory)?;
        let reader =
            Arc::new(private_reader(&directory).map_err(|_| rejected("unsafe_audit_directory"))?);
        let shadow = shadow::Journal::new(directory.join("shadow"), Arc::clone(&reader));
        let mut journal = Self {
            file,
            reader,
            active_keys: HashSet::new(),
            lifecycle_keys: HashSet::new(),
            retired: VecDeque::new(),
            max_retained,
        };
        journal.restore()?;
        journal.trim(&shadow)?;
        Ok((journal, shadow))
    }

    fn restore(&mut self) -> Result<()> {
        // A pre-existing directory can already exceed the reader's inventory limit.
        // Verify each candidate separately and preserve unknown or damaged history.
        let mut closed = Vec::new();
        for entry in fs::read_dir(self.reader.pinned_path())? {
            let entry = entry?;
            let name = entry.file_name();
            let Some(key) = name.to_str().and_then(|s| s.strip_suffix(".jsonl")) else {
                continue;
            };
            let Ok(page) = self.reader.read(key, None, None, 1, &|| false) else {
                continue;
            };
            let plan = &page.initial["record"]["plan"];
            if is_receipt(plan) {
                self.lifecycle_keys.insert(key.to_owned());
            } else if page.terminal && ordinary(plan) {
                let metadata = match entry.metadata() {
                    Ok(metadata) => metadata,
                    Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
                    Err(error) => return Err(error.into()),
                };
                closed.push((metadata.modified()?, key.to_owned()));
            }
        }
        // Release times are not persisted. Break equal modification times by key.
        closed.sort_unstable();
        self.retired = closed.into_iter().map(|(_, key)| key).collect();
        Ok(())
    }

    fn claim(&mut self, key: &str, record: &Value) -> std::result::Result<Value, JournalError> {
        let evidence = self.file.claim(key, record)?;
        self.active_keys.insert(key.to_owned());
        Ok(evidence)
    }

    fn trim(&mut self, shadow: &shadow::Journal) -> Result<()> {
        while self.retired.len() > self.max_retained {
            let Some(key) = self.retired.pop_front() else {
                break;
            };
            if self.active_keys.contains(&key) || self.lifecycle_keys.contains(&key) {
                continue;
            }
            remove_chain(&self.reader, &key)?;
            shadow.remove(&key);
        }
        Ok(())
    }
}

fn is_receipt(plan: &Value) -> bool {
    plan["kind"] == "lifecycle_callback_retirement"
        || plan["publicProjectionGap"] == "aw.lifecycle_projection_unavailable"
        || plan.get("stop_handle").is_some()
        || plan.get("stop_input_digest").is_some()
        || plan["event"]["name"]
            .as_str()
            .is_some_and(aw_adapter::callback::uses_receipt)
}

fn ordinary(plan: &Value) -> bool {
    match plan["kind"].as_str() {
        Some("event") => plan["event"]["name"]
            .as_str()
            .is_some_and(aw_contracts::source::is_hook_event),
        // Scope confirmations also use fresh keys, despite their lifecycle metadata.
        Some(
            "run"
            | "preparation"
            | "policy_update"
            | "runtime_fact"
            | "scope_acknowledged"
            | "instance_owner"
            | "task_scope"
            | "scope_watched"
            | "scope_bridge_invalid"
            | "sdk_control_requested"
            | "sdk_control_acknowledged"
            | "registration_ready"
            | "registration_prepared"
            | "process_association"
            | "bridge_ready",
        ) => true,
        _ => false,
    }
}

pub(super) fn private_reader(
    directory: &Path,
) -> std::result::Result<JournalReader, reader::Error> {
    // SAFETY: geteuid has no pointer arguments or preconditions.
    JournalReader::open(directory, unsafe { libc::geteuid() })
}

pub(super) fn remove_chain(reader: &JournalReader, key: &str) -> Result<()> {
    // Only validated journal keys reach the queue. Pin the parent for the unlink.
    let path = reader.pinned_path().join(format!("{key}.jsonl"));
    let metadata = match fs::symlink_metadata(&path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error.into()),
    };
    // SAFETY: geteuid has no pointer arguments or preconditions.
    if !metadata.is_file()
        || metadata.uid() != unsafe { libc::geteuid() }
        || metadata.mode() & 0o7777 != 0o600
        || metadata.nlink() != 1
    {
        return Err(rejected("unsafe_audit_file"));
    }
    match fs::remove_file(path) {
        Err(error) if error.kind() != io::ErrorKind::NotFound => Err(error.into()),
        _ => Ok(()),
    }
}

impl Audit {
    pub(crate) fn claim(&self, key: &str, record: Value) -> Result<Value> {
        self.mutate(false, |journal| journal.claim(key, &record))
    }

    /// Reserve a stable lifecycle identity within this Service/instance generation.
    /// The already-required journal is the exact receipt after its lease is retired.
    pub(crate) fn lifecycle_claimed(&self, key: &str) -> Result<bool> {
        match fs::symlink_metadata(self.directory.join(format!("{key}.jsonl"))) {
            Ok(_) => Ok(true),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(false),
            Err(error) => Err(error.into()),
        }
    }

    pub(crate) fn claim_lifecycle(&self, key: &str, record: Value) -> Result<Value> {
        self.mutate(true, |journal| {
            let evidence = journal.file.claim(key, &record)?;
            journal.lifecycle_keys.insert(key.to_owned());
            Ok(evidence)
        })
    }

    // Optional chains can fail independently of the synchronous execution journal.
    pub(crate) fn claim_observation(&self, key: &str, record: Value) -> Result<Value> {
        self.journal
            .lock()
            .map_err(|_| rejected("observation_audit_unavailable"))?
            .claim(key, &record)
            .map_err(|_| rejected("observation_audit_unavailable"))
    }

    pub(crate) fn release(&self, key: &str) {
        if let Ok(mut journal) = self.journal.lock() {
            journal.file.release(key);
            if journal.active_keys.remove(key) {
                journal.retired.push_back(key.to_owned());
                if journal.trim(&self.shadow).is_err() {
                    self.failed.store(true, Ordering::Release);
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::{os::unix::fs::symlink, time::SystemTime};

    fn key(id: u32) -> String {
        format!("{id:064x}")
    }

    fn event() -> Value {
        json!({"kind":"event","event":{"name":"tool.before"}})
    }

    fn close(audit: &Audit, key: &str) {
        audit.append(key, json!({"phase":"closed"})).unwrap();
        audit.release(key);
    }

    fn rotate(audit: &Audit, id: u32) {
        let key = key(id);
        audit.claim(&key, event()).unwrap();
        close(audit, &key);
    }

    fn inventory(path: &Path) -> Vec<String> {
        private_reader(path)
            .unwrap()
            .enumerate(None, None, None, 64, &|| false)
            .unwrap()
            .keys
    }

    #[test]
    fn events_and_observations_share_one_release_window_with_shadows() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("audit");
        let audit = Audit::open(&path, 4).unwrap();
        let shadow = path.join("shadow");
        for id in 0..12 {
            let key = key(id);
            if id % 2 == 0 {
                audit.claim(&key, event()).unwrap();
            } else {
                audit
                    .claim_observation(&key, json!({"kind":"run","phase":"launch_prepared"}))
                    .unwrap();
            }
            audit.shadow.write(&key, vec![json!({"phase":"shadow"})]);
        }
        // Reverse claim order to distinguish FIFO by release from creation order.
        for id in (0..12).rev() {
            let key = key(id);
            if id % 2 == 0 {
                close(&audit, &key);
            } else {
                audit
                    .append_observation(&key, json!({"phase":"closed"}))
                    .unwrap();
                audit.release(&key);
            }
            audit.release(&key);
        }
        let expected: Vec<_> = (0..4).map(key).collect();
        assert_eq!(inventory(&path), expected);
        assert_eq!(inventory(&shadow), expected);
        for key in expected {
            let chain = audit.read(&key).unwrap();
            assert_eq!(chain["terminal"], true);
            assert_eq!(chain["records"].as_array().unwrap().len(), 2);
            assert_eq!(chain["shadow_records"].as_array().unwrap().len(), 3);
        }
        assert!(
            matches!(audit.read(&key(11)), Err(crate::Error::Rejected(code)) if code == "unknown_audit_key")
        );
        audit
            .shadow
            .write(&key(11), vec![json!({"phase":"shadow"})]);
        assert!(!shadow.join(format!("{}.jsonl", key(11))).exists());
        assert!(!audit.shadow.failed());
    }

    #[test]
    fn active_claims_and_receipts_survive_rotation_and_restart() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("audit");
        let audit = Audit::open(&path, 2).unwrap();
        audit.claim(&key(0), event()).unwrap();
        audit
            .claim_observation(&key(1), json!({"kind":"run"}))
            .unwrap();
        for (id, plan) in [
            (
                2,
                json!({"kind":"event","event":{"name":"model.before_request"}}),
            ),
            (3, json!({"kind":"lifecycle_callback_retirement"})),
            (
                4,
                json!({"kind":"event","event":{"name":"turn.stop"},"stop_handle":{"event_id":key(4)}}),
            ),
            (
                5,
                json!({"kind":"event","publicProjectionGap":"aw.lifecycle_projection_unavailable"}),
            ),
        ] {
            audit.claim_lifecycle(&key(id), plan).unwrap();
            close(&audit, &key(id));
        }
        let check = |audit: &Audit| {
            for id in 0..2 {
                assert_eq!(audit.read(&key(id)).unwrap()["terminal"], false);
            }
            for id in 2..6 {
                assert!(audit.lifecycle_claimed(&key(id)).unwrap());
                assert!(matches!(audit.claim_lifecycle(&key(id), event()),
                    Err(crate::Error::Rejected(code)) if code == "native_event_closed"));
            }
            assert_eq!(
                audit.read(&key(4)).unwrap()["records"][0]["record"]["plan"]["stop_handle"]
                    ["event_id"],
                key(4)
            );
            assert!(audit.healthy());
            assert_eq!(inventory(&path).len(), 8);
        };
        for id in 6..30 {
            rotate(&audit, id);
        }
        audit.append(&key(0), json!({"phase":"started"})).unwrap();
        audit
            .append_observation(&key(1), json!({"phase":"observed"}))
            .unwrap();
        check(&audit);
        drop(audit);
        let audit = Audit::open(&path, 2).unwrap();
        for id in 30..40 {
            rotate(&audit, id);
        }
        check(&audit);
    }

    #[test]
    fn reopening_trims_verified_history_by_mtime_then_key() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("audit");
        let audit = Audit::new(&path).unwrap();
        for id in 0..8 {
            let plan = match id {
                0 => json!({"kind":"run"}),
                1 => json!({"kind":"scope_acknowledged"}),
                _ => event(),
            };
            audit.claim(&key(id), plan).unwrap();
            close(&audit, &key(id));
            audit
                .shadow
                .write(&key(id), vec![json!({"phase":"shadow"})]);
            let file = fs::File::open(path.join(format!("{}.jsonl", key(id)))).unwrap();
            let secs = if id == 2 { 10 } else { 1 };
            file.set_modified(SystemTime::UNIX_EPOCH + std::time::Duration::from_secs(secs))
                .unwrap();
        }
        audit.claim(&key(8), json!({"kind":"unknown"})).unwrap();
        close(&audit, &key(8));
        fs::write(path.join(format!("{}.jsonl", key(9))), b"partial").unwrap();
        drop(audit);
        let audit = Audit::open(&path, 3).unwrap();
        assert_eq!(inventory(&path), [2, 6, 7, 8, 9].map(key));
        assert_eq!(inventory(&path.join("shadow")), [2, 6, 7].map(key));
        rotate(&audit, 10);
        assert_eq!(inventory(&path), [2, 7, 8, 9, 10].map(key));
        drop(audit);
        let audit = Audit::open(&path, 3).unwrap();
        rotate(&audit, 11);
        assert_eq!(inventory(&path), [2, 8, 9, 10, 11].map(key));
    }

    #[test]
    fn eviction_stays_in_the_original_directory_after_path_replacement() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("audit");
        let audit = Audit::open(&path, 1).unwrap();
        rotate(&audit, 0);
        audit.claim(&key(1), event()).unwrap();
        audit.append(&key(1), json!({"phase":"closed"})).unwrap();
        let other = root.path().join("other");
        rotate(&Audit::new(&other).unwrap(), 0);
        let original = root.path().join("original");
        fs::rename(&path, &original).unwrap();
        symlink(&other, &path).unwrap();
        audit.release(&key(1));
        assert_eq!(inventory(&original), [key(1)]);
        assert_eq!(inventory(&other), [key(0)]);
        assert!(audit.healthy());
    }

    #[test]
    fn missing_files_and_a_redirected_shadow_directory_do_not_break_admission() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("audit");
        let audit = Audit::open(&path, 1).unwrap();
        rotate(&audit, 0);
        fs::remove_file(path.join(format!("{}.jsonl", key(0)))).unwrap();
        rotate(&audit, 1);
        assert!(audit.healthy());
        assert!(!audit.shadow.failed());
        let other = root.path().join("other");
        let unrelated = Audit::new(&other).unwrap();
        rotate(&unrelated, 1);
        symlink(&other, path.join("shadow")).unwrap();
        rotate(&audit, 2);
        assert!(audit.healthy());
        assert!(audit.shadow.failed());
        assert_eq!(inventory(&other), [key(1)]);
        assert_eq!(inventory(&path), [key(2)]);
    }
}
