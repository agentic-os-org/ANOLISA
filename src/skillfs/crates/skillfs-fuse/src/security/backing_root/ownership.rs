//! Identities needed to finish backing cleanup after a worker exits.

use std::fs;
use std::io;
use std::os::fd::AsFd;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;

use serde::{Deserialize, Serialize};

use super::LedgerBackingRoot;
use crate::proc_mounts::{fd_mount_id, mountinfo_id_for_target};

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub(super) struct DirectoryId(u64, u64);

impl From<&fs::Metadata> for DirectoryId {
    fn from(meta: &fs::Metadata) -> Self {
        Self(meta.dev(), meta.ino())
    }
}

/// Mount and directory reached at a backing path in its mount namespace.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct BackingIdentity {
    mount_id: u64,
    root: DirectoryId,
}

impl BackingIdentity {
    /// Capture the leaf before setup or while comparing a recovered bind.
    pub fn observe(path: &Path) -> io::Result<Option<Self>> {
        match fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_PATH | libc::O_NOFOLLOW)
            .open(path)
        {
            Ok(file) => Self::from_file(&file).map(Some),
            Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
            Err(e) => Err(e),
        }
    }

    pub(super) fn from_file(file: &fs::File) -> io::Result<Self> {
        Ok(Self {
            mount_id: fd_mount_id(file.as_fd())?,
            root: DirectoryId::from(&file.metadata()?),
        })
    }
}

/// Resources created by one backing setup, suitable for recording in the
/// managed instance's private state. Existing directories remain operator-owned.
#[derive(Clone, Debug, Default, Deserialize, Serialize)]
pub struct BackingOwnership {
    pub(super) bind: Option<BackingIdentity>,
    pub(super) directory: Option<DirectoryId>,
}

impl BackingOwnership {
    /// Release the recorded resources at `path` after the FUSE session ends.
    /// A repeated call accepts completed steps and leaves replacements intact.
    pub fn release(&mut self, path: &Path) -> io::Result<()> {
        if let Some(bind) = &self.bind {
            let table = fs::read("/proc/self/mountinfo")?;
            let id = bind.mount_id.to_string();
            if table
                .split(|&b| b == b'\n')
                .any(|line| line.split(|&b| b == b' ').next() == Some(id.as_bytes()))
            {
                if mountinfo_id_for_target(&table, path.as_os_str().as_encoded_bytes())
                    != Some(bind.mount_id)
                    || BackingIdentity::observe(path)?.as_ref() != Some(bind)
                {
                    return Err(io::Error::other("backing mount identity changed"));
                }
                LedgerBackingRoot::do_umount(path)?;
            }
            self.bind = None;
        }
        if let Some(directory) = self.directory {
            match fs::symlink_metadata(path) {
                Ok(meta) if meta.is_dir() && DirectoryId::from(&meta) == directory => {
                    fs::remove_dir(path)?;
                }
                Ok(_) => return Err(io::Error::other("backing directory identity changed")),
                Err(e) if e.kind() == io::ErrorKind::NotFound => {}
                Err(e) => return Err(e),
            }
            self.directory = None;
        }
        Ok(())
    }
}
