//! Keep backing cleanup recoverable across worker and supervisor exits.

use std::fs;
use std::io;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use skillfs_fuse::security::control_socket::resolve_peer_starttime;
use skillfs_fuse::security::{
    LedgerBackingRoot,
    backing_root::{BackingIdentity, BackingOwnership},
};

use super::{ManagedPaths, ManagedState, STATE_STAGING_SEQUENCE, instance_id_for, worker_fsname};

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;

#[derive(Serialize, Deserialize)]
enum Phase {
    Preparing(Option<BackingIdentity>),
    Ready(BackingOwnership),
}

#[derive(Serialize, Deserialize)]
struct Record {
    fsname: String,
    namespace: u64,
    worker_pid: u32,
    worker_start_ticks: u64,
    path: PathBuf,
    phase: Phase,
}

impl Record {
    fn save(&self, path: &Path) -> Result<()> {
        super::write_staged(path, &serde_json::to_string(self)?, &STATE_STAGING_SEQUENCE)
    }

    fn release(self) -> Result<()> {
        match self.phase {
            Phase::Ready(mut owned) => owned.release(&self.path).map_err(|e| {
                format!(
                    "cannot release managed backing '{}': {e}",
                    self.path.display()
                )
            })?,
            Phase::Preparing(original) if BackingIdentity::observe(&self.path)? != original => {
                return Err(format!(
                    "backing setup was interrupted at '{}'; verify and restore its original mount and directory before retrying stop",
                    self.path.display()
                ).into());
            }
            Phase::Preparing(_) => {}
        }
        Ok(())
    }
}

/// Record intent before creating a managed backing alias. Publishing the
/// acquired identities precedes readiness and all subsequent worker I/O.
pub(crate) fn setup(
    source: &Path,
    backing: &Path,
    mountpoint: &Path,
    in_place: bool,
) -> Result<LedgerBackingRoot> {
    let Some(fsname) = worker_fsname() else {
        return Ok(LedgerBackingRoot::setup(
            source, backing, mountpoint, in_place,
        )?);
    };
    let paths = ManagedPaths::new(&instance_id_for(mountpoint));
    let record_path = paths.state.with_extension("backing.json");
    if record_path.try_exists()? {
        return Err(format!(
            "backing cleanup for '{}' is still pending",
            mountpoint.display()
        )
        .into());
    }
    let path = crate::resolve_daemon_facing_path(backing).ok_or_else(|| {
        format!(
            "cannot resolve managed backing root '{}'",
            backing.display()
        )
    })?;
    let worker_pid = std::process::id();
    let mut record = Record {
        fsname: fsname.clone(),
        namespace: fs::metadata("/proc/self/ns/mnt")?.ino(),
        worker_pid,
        worker_start_ticks: resolve_peer_starttime(worker_pid)
            .ok_or("backing worker start time unavailable")?,
        phase: Phase::Preparing(BackingIdentity::observe(&path)?),
        path,
    };
    record.save(&record_path)?;
    let root =
        LedgerBackingRoot::setup_with_fsname(source, backing, mountpoint, in_place, Some(fsname))?;
    record.path = root.path().to_owned();
    record.phase = Phase::Ready(root.ownership());
    record.save(&record_path)?;
    Ok(root)
}

/// Called with the FUSE endpoint free and the previous worker gone, before
/// either launching a replacement worker or reporting a successful stop.
pub(super) fn recover(paths: &ManagedPaths, mountpoint: &Path) -> Result<()> {
    let file = paths.state.with_extension("backing.json");
    let bytes = match fs::read(&file) {
        Ok(bytes) => bytes,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(e.into()),
    };
    let record: Record = serde_json::from_slice(&bytes)?;
    let state = ManagedState::load(&paths.state)?;
    if state.fsname.as_deref() != Some(&record.fsname)
        || Path::new(&state.mountpoint) != mountpoint
        || state.instance_id != instance_id_for(mountpoint)
        || record.namespace != fs::metadata("/proc/self/ns/mnt")?.ino()
    {
        return Err(
            "backing record belongs to a different managed instance or mount namespace".into(),
        );
    }
    // A missing PID file or an upgraded executable can hide a worker from
    // ordinary stop signaling. Its recorded process generation still owns cleanup.
    if resolve_peer_starttime(record.worker_pid) == Some(record.worker_start_ticks)
        && Path::new(&format!("/proc/{}/exe", record.worker_pid)).try_exists()?
    {
        return Err(format!(
            "backing cleanup is still owned by worker {}",
            record.worker_pid
        )
        .into());
    }
    record.release()?;
    fs::remove_file(file)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn interrupted_setup_preserves_any_unidentified_new_directory() {
        let temp = tempfile::tempdir().unwrap();
        let path = temp.path().join("backing");
        let intent = || Record {
            path: path.clone(),
            fsname: "skillfs-test".into(),
            namespace: 0,
            worker_pid: 0,
            worker_start_ticks: 0,
            phase: Phase::Preparing(None),
        };
        intent().release().expect("nothing was created");
        fs::create_dir(&path).unwrap();
        assert!(intent().release().is_err());
        assert!(path.is_dir());
        fs::remove_dir(&path).unwrap();
        intent()
            .release()
            .expect("operator restored the original path");
    }
}
