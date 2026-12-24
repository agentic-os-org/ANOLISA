//! Private, best-effort observation chains keyed by the associated event.

use super::retention::{private_reader, remove_chain};
use aw_core::{
    journal::{reader::JournalReader, FileJournal},
    ports::Journal as _,
};
use serde_json::{json, Value};
use std::{
    fs,
    path::PathBuf,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
};

pub(crate) struct Journal {
    directory: PathBuf,
    primary: Arc<JournalReader>,
    journal: Mutex<Option<FileJournal>>,
    failed: AtomicBool,
}

impl Journal {
    pub(super) fn new(directory: PathBuf, primary: Arc<JournalReader>) -> Self {
        Self {
            directory,
            primary,
            journal: Mutex::new(None),
            failed: AtomicBool::new(false),
        }
    }

    pub(crate) fn write(&self, key: &str, records: Vec<Value>) {
        if records.is_empty() || self.failed.load(Ordering::Acquire) {
            return;
        }
        // An optional record may be dropped under contention. No caller waits
        // for an observation write to make progress on the primary journal.
        let Ok(mut journal) = self.journal.try_lock() else {
            return;
        };
        if self.failed.load(Ordering::Acquire) {
            return;
        }
        let result = (|| -> crate::Result<()> {
            if journal.is_none() {
                super::check_directory(&self.directory)?;
                *journal = Some(
                    FileJournal::new(&self.directory)
                        .map_err(|_| crate::rejected("shadow_audit_unavailable"))?,
                );
            }
            let Some(journal) = journal.as_mut() else {
                return Err(crate::rejected("shadow_audit_unavailable"));
            };
            let unavailable = |_| crate::rejected("shadow_audit_unavailable");
            let result = (|| {
                journal
                    .claim(key, &json!({"kind":"shadow","event_id":key}))
                    .map_err(unavailable)?;
                // Shadow evaluation may finish after the primary chain was evicted.
                // Check after creating the file so either writer or evictor removes it.
                if !self
                    .primary
                    .pinned_path()
                    .join(format!("{key}.jsonl"))
                    .try_exists()?
                {
                    self.remove(key);
                    return Ok(());
                }
                for mut record in records {
                    record["createdAt"] = json!(crate::runtime::facts::timestamp()?);
                    journal.append(key, &record).map_err(unavailable)?;
                }
                journal
                    .append(key, &json!({"phase":"closed","status":"observed"}))
                    .map_err(unavailable)?;
                Ok(())
            })();
            journal.release(key);
            result
        })();
        if result.is_err() {
            self.failed.store(true, Ordering::Release);
        }
    }

    pub(super) fn remove(&self, key: &str) {
        // Never wait for an optional writer while holding the primary journal lock.
        let failed = match private_reader(&self.primary.pinned_path().join("shadow")) {
            Ok(reader) => remove_chain(&reader, key).is_err(),
            Err(aw_core::journal::reader::Error::Missing) => false,
            Err(_) => true,
        };
        if failed {
            self.failed.store(true, Ordering::Release);
        }
    }

    pub(super) fn read(&self, key: &str, max_bytes: u64) -> Option<Vec<Value>> {
        let path = self.directory.join(format!("{key}.jsonl"));
        self.read_chain(key, max_bytes, || fs::symlink_metadata(&path).ok())
    }

    fn read_chain(
        &self,
        key: &str,
        max_bytes: u64,
        mut metadata: impl FnMut() -> Option<fs::Metadata>,
    ) -> Option<Vec<Value>> {
        // Polling an absent record leaves its writer free to create the chain.
        metadata()?;
        let journal = self.journal.try_lock().ok()?;
        // A writer can finish the chain between the existence probe and this lock.
        let metadata = metadata()?;
        if !metadata.is_file() || metadata.len() > max_bytes {
            return None;
        }
        // This also lets a new service generation read a previously closed chain.
        match journal.as_ref() {
            Some(journal) => journal.read(key).ok(),
            None => {
                super::check_directory(&self.directory).ok()?;
                FileJournal::new(&self.directory).ok()?.read(key).ok()
            }
        }
    }

    #[cfg(test)]
    pub(crate) fn failed(&self) -> bool {
        self.failed.load(Ordering::Acquire)
    }
}

pub(crate) fn unassessed<'a>(
    steps: impl Iterator<Item = &'a aw_core::admission::AdmittedStep>,
    reason: &str,
) -> Option<Value> {
    let steps: Vec<_> = steps.map(|step| &step.step_id).collect();
    (!steps.is_empty())
        .then(|| json!({"phase":"shadow","status":"not_evaluated","reason":reason,"steps":steps}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn read_checks_the_chain_size_after_a_writer_finishes() {
        let dir = tempfile::tempdir().unwrap();
        let audit = super::super::Audit::new(&dir.path().join("audit")).unwrap();
        let shadow = &audit.shadow;
        let key = "a".repeat(64);
        let path = shadow.directory.join(format!("{key}.jsonl"));
        let mut writer = shadow.journal.lock().unwrap();
        let journal = writer.insert(FileJournal::new(&shadow.directory).unwrap());
        journal.claim(&key, &json!({"kind":"shadow"})).unwrap();

        let initial = fs::symlink_metadata(&path).unwrap().len();
        assert!(shadow.read(&key, initial).is_none());
        drop(writer);

        let mut probes = 0;
        let result = shadow.read_chain(&key, initial, || {
            let metadata = fs::symlink_metadata(&path).unwrap();
            probes += 1;
            if probes == 1 {
                // Finish the chain after the reader has seen its initial size.
                let mut writer = shadow.journal.try_lock().unwrap();
                let journal = writer.as_mut().unwrap();
                journal.append(&key, &json!({"phase":"closed"})).unwrap();
                journal.release(&key);
            } else {
                assert!(shadow.journal.try_lock().is_err());
            }
            Some(metadata)
        });
        assert!(result.is_none());
        assert_eq!(probes, 2);
        let size = fs::symlink_metadata(&path).unwrap().len();
        assert!(size > initial);
        assert!(shadow.read(&key, size - 1).is_none());
        assert_eq!(shadow.read(&key, size).unwrap().len(), 2);
    }
}
