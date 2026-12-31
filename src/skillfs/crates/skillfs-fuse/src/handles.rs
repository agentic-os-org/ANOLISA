//! File and directory handle bookkeeping for the FUSE layer.
//!
//! Tracks the per-open state (`HandleEntry`) and per-opendir snapshot
//! (`DirHandleEntry`) referenced by FUSE callbacks via `fh` values, and
//! provides the `O_*` -> `OpenOptions` helper used at `open`/`create`
//! time.

use std::collections::HashMap;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};

use fuser::FileType;
use parking_lot::RwLock;

use crate::security::ActiveTarget;

pub(crate) struct HandleEntry {
    #[allow(dead_code)]
    pub(crate) ino: u64,
    pub(crate) flags: i32,
    pub(crate) file: Option<std::fs::File>,
    pub(crate) append_mode: bool,
    pub(crate) pinned_target: Option<ActiveTarget>,
    pub(crate) transformed: Option<Arc<str>>,
}

/// Directory handle entry with snapshot of entries at opendir time
pub(crate) struct DirHandleEntry {
    #[allow(dead_code)]
    pub(crate) ino: u64,
    /// Ordered snapshot of directory entries, frozen at opendir time.
    /// Each entry: (inode, file_type, name)
    pub(crate) entries: Vec<(u64, FileType, String)>,
    /// Physical directory fd for fsyncdir. None for virtual directories.
    pub(crate) dir_file: Option<std::fs::File>,
}

#[derive(Default)]
struct FileHandles {
    entries: HashMap<u64, HandleEntry>,
    captured_bytes: usize,
    captured_count: usize,
}

pub(crate) struct HandleManager {
    next_fh: AtomicU64,
    handles: RwLock<FileHandles>,
    max_captured_bytes: usize,
    max_captured_count: usize,
    dir_handles: RwLock<HashMap<u64, DirHandleEntry>>,
}

impl HandleManager {
    pub(crate) fn new() -> Self {
        Self {
            next_fh: AtomicU64::new(1),
            handles: RwLock::new(FileHandles::default()),
            max_captured_bytes: 64 * 1024 * 1024,
            max_captured_count: 1024,
            dir_handles: RwLock::new(HashMap::new()),
        }
    }

    pub(crate) fn allocate(
        &self,
        ino: u64,
        flags: i32,
        file: Option<std::fs::File>,
        pinned_target: Option<ActiveTarget>,
    ) -> u64 {
        let fh = self.next_fh.fetch_add(1, Ordering::Relaxed);
        let append_mode = (flags & libc::O_APPEND) != 0;
        self.handles.write().entries.insert(
            fh,
            HandleEntry {
                ino,
                flags,
                file,
                append_mode,
                pinned_target,
                transformed: None,
            },
        );
        fh
    }

    // Charge each handle even when its Arc is shared with another handle.
    // This conservative budget needs no allocation-identity side table.
    pub(crate) fn allocate_captured(
        &self,
        ino: u64,
        flags: i32,
        pinned_target: Option<ActiveTarget>,
        content: Arc<str>,
    ) -> Result<u64, i32> {
        let mut handles = self.handles.write();
        if handles.captured_count >= self.max_captured_count
            || content.len() > self.max_captured_bytes - handles.captured_bytes
        {
            return Err(libc::ENOMEM);
        }
        let fh = self.next_fh.fetch_add(1, Ordering::Relaxed);
        handles.captured_bytes += content.len();
        handles.captured_count += 1;
        handles.entries.insert(
            fh,
            HandleEntry {
                ino,
                flags,
                file: None,
                append_mode: (flags & libc::O_APPEND) != 0,
                pinned_target,
                transformed: Some(content),
            },
        );
        Ok(fh)
    }

    /// Allocate a directory handle with a frozen snapshot
    pub(crate) fn allocate_dir(
        &self,
        ino: u64,
        entries: Vec<(u64, FileType, String)>,
        dir_file: Option<std::fs::File>,
    ) -> u64 {
        let fh = self.next_fh.fetch_add(1, Ordering::Relaxed);
        self.dir_handles.write().insert(
            fh,
            DirHandleEntry {
                ino,
                entries,
                dir_file,
            },
        );
        fh
    }

    /// Perform sync on the directory handle's physical fd.
    /// Returns Some(Ok(())) for virtual dirs or successful sync,
    /// Some(Err(e)) for sync failure, None if fh not found.
    pub(crate) fn sync_dir(&self, fh: u64, datasync: bool) -> Option<std::io::Result<()>> {
        let handles = self.dir_handles.read();
        handles.get(&fh).map(|entry| {
            match &entry.dir_file {
                Some(file) => {
                    if datasync {
                        file.sync_data()
                    } else {
                        file.sync_all()
                    }
                }
                None => Ok(()), // Virtual directory: no-op success
            }
        })
    }

    /// Get a clone of the directory snapshot entries
    pub(crate) fn get_dir_entries(&self, fh: u64) -> Option<Vec<(u64, FileType, String)>> {
        self.dir_handles.read().get(&fh).map(|e| e.entries.clone())
    }

    /// Remove a directory handle, returns true if it existed
    pub(crate) fn remove_dir(&self, fh: u64) -> bool {
        self.dir_handles.write().remove(&fh).is_some()
    }

    /// Run `f` on the first handle (in arbitrary order) whose `ino` matches
    /// the given inode AND whose entry carries a real fd. Used by `getattr`
    /// to satisfy POSIX `fstat`-after-`unlink`: the kernel's
    /// `vfs_fstat` path forwards to FUSE getattr WITHOUT setting
    /// `FUSE_GETATTR_FH`, so we cannot just consult the `fh` argument.
    /// Returns `None` if no such handle exists (caller falls back to
    /// path-based stat or ENOENT).
    pub(crate) fn with_handle_for_ino<R>(
        &self,
        ino: u64,
        f: impl FnOnce(&std::fs::File) -> R,
    ) -> Option<R> {
        let handles = self.handles.read();
        for entry in handles.entries.values() {
            if entry.ino == ino {
                if let Some(ref file) = entry.file {
                    return Some(f(file));
                }
            }
        }
        None
    }

    /// Linux can omit the handle on fstat. In that case use an upper bound
    /// across captured versions so no reader is told to stop before its EOF.
    pub(crate) fn captured_size(&self, ino: u64, fh: Option<u64>) -> Option<u64> {
        let handles = self.handles.read();
        let size = |entry: &HandleEntry| {
            if entry.ino != ino {
                return None;
            }
            entry.transformed.as_ref().map(|text| text.len() as u64)
        };
        match fh {
            Some(fh) => handles.entries.get(&fh).and_then(size),
            None => handles.entries.values().filter_map(size).max(),
        }
    }

    pub(crate) fn with_handle<R>(&self, fh: u64, f: impl FnOnce(&HandleEntry) -> R) -> Option<R> {
        let handles = self.handles.read();
        handles.entries.get(&fh).map(f)
    }

    pub(crate) fn with_handle_mut<R>(
        &self,
        fh: u64,
        f: impl FnOnce(&mut HandleEntry) -> R,
    ) -> Option<R> {
        let mut handles = self.handles.write();
        handles.entries.get_mut(&fh).map(f)
    }

    pub(crate) fn remove(&self, fh: u64) -> Option<HandleEntry> {
        let mut handles = self.handles.write();
        let entry = handles.entries.remove(&fh)?;
        if let Some(content) = &entry.transformed {
            handles.captured_bytes -= content.len();
            handles.captured_count -= 1;
        }
        Some(entry)
    }
}

pub(crate) fn backing_file_flags(flags: i32) -> i32 {
    match flags & libc::O_ACCMODE {
        libc::O_WRONLY | libc::O_RDWR => flags & (libc::O_ACCMODE | libc::O_APPEND | libc::O_TRUNC),
        _ => libc::O_RDONLY,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn captured_size_respects_the_handle_and_inode() -> Result<(), i32> {
        let manager = HandleManager::new();
        let long = manager.allocate_captured(1, libc::O_RDONLY, None, "long".into())?;
        let short = manager.allocate_captured(1, libc::O_RDONLY, None, "a".into())?;
        assert_eq!(manager.captured_size(1, Some(short)), Some(1));
        assert_eq!(manager.captured_size(2, Some(long)), None);
        assert_eq!(manager.captured_size(1, None), Some(4));
        manager.remove(long);
        assert_eq!(manager.captured_size(1, None), Some(1));
        manager.remove(short);
        assert_eq!(manager.captured_size(1, None), None);
        Ok(())
    }

    #[test]
    fn captured_budget_rejects_excess_and_release_restores_capacity() {
        let manager = HandleManager {
            max_captured_bytes: 8,
            max_captured_count: 2,
            ..HandleManager::new()
        };
        let shared: Arc<str> = "1234".into();
        let a = manager
            .allocate_captured(1, libc::O_RDONLY, None, shared.clone())
            .unwrap();
        let b = manager
            .allocate_captured(2, libc::O_RDONLY, None, shared.clone())
            .unwrap();
        assert_eq!(
            manager.allocate_captured(3, libc::O_RDONLY, None, shared.clone()),
            Err(libc::ENOMEM)
        );
        // Raw and writable handles do not consume the captured budget.
        let raw = manager.allocate(4, libc::O_RDWR, None, None);
        drop(manager.remove(raw));
        drop(manager.remove(a));
        assert!(manager.remove(a).is_none());
        let c = manager
            .allocate_captured(3, libc::O_RDONLY, None, shared)
            .unwrap();
        drop(manager.remove(b));
        drop(manager.remove(c));
        assert_eq!(manager.handles.read().captured_bytes, 0);
        assert_eq!(manager.handles.read().captured_count, 0);
        assert_eq!(
            manager.allocate_captured(1, libc::O_RDONLY, None, "oversized".into()),
            Err(libc::ENOMEM)
        );
        let empty = manager
            .allocate_captured(1, libc::O_RDONLY, None, "".into())
            .unwrap();
        manager
            .allocate_captured(1, libc::O_RDONLY, None, "".into())
            .unwrap();
        assert_eq!(
            manager.allocate_captured(1, libc::O_RDONLY, None, "".into()),
            Err(libc::ENOMEM)
        );
        drop(manager.remove(empty));
        manager
            .allocate_captured(1, libc::O_RDONLY, None, "".into())
            .unwrap();
    }

    #[test]
    fn concurrent_captured_admission_is_bounded() {
        let manager = HandleManager {
            max_captured_bytes: 8,
            max_captured_count: 8,
            ..HandleManager::new()
        };
        let barrier = std::sync::Barrier::new(16);
        std::thread::scope(|scope| {
            let mut workers = Vec::new();
            for ino in 0..16 {
                workers.push(scope.spawn({
                    let manager = &manager;
                    let barrier = &barrier;
                    move || {
                        barrier.wait();
                        manager.allocate_captured(ino, libc::O_RDONLY, None, "1234".into())
                    }
                }));
            }
            let admitted: Vec<_> = workers
                .into_iter()
                .filter_map(|worker| worker.join().unwrap().ok())
                .collect();
            assert_eq!(admitted.len(), 2);
            assert_eq!(manager.handles.read().captured_bytes, 8);
            for fh in admitted {
                drop(manager.remove(fh));
            }
        });
        assert_eq!(manager.handles.read().captured_bytes, 0);
    }
}
