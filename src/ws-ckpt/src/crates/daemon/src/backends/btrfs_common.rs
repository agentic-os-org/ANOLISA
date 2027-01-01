use std::collections::{HashMap, HashSet};
use std::ffi::OsString;
use std::os::fd::{AsFd, AsRawFd, FromRawFd, OwnedFd};
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::Arc;
use std::time::Duration;

use anyhow::{bail, Context, Result};
use nix::errno::Errno;
use nix::fcntl::{openat, readlinkat, AtFlags, OFlag};
use nix::sys::stat::{fstat, fstatat, Mode, SFlag};
use nix::unistd::{symlinkat, unlinkat, UnlinkatFlags};
use tokio::fs::File;
use tokio::io::{AsyncBufReadExt, AsyncRead, AsyncReadExt, BufReader};
use tokio::process::Command;
use tracing::{debug, error, info, warn};
use ws_ckpt_common::backend::{
    CreateAdmissionRefused, DiffError, InitPermissionDenied, SnapshotDeleteOutcome,
};
use ws_ckpt_common::{ChangeType, DiffEntry};

use super::fd_fs::{
    dir_identity_from_fd, dir_identity_matches, dir_is_empty_at, open_nofollow_dir,
    read_dir_entries_fd, remove_verified_dir_all_at, rename_noreplace_at, DirIdentity,
};
use crate::util::proc_mounts_in;

/// Name prefix of a pre-init backup that is being deleted. Whatever carries it
/// may be half deleted and is never offered for restore.
const DISCARD_PREFIX: &str = ".ws-ckpt-discard.";

/// Verify that `path` (and its immediate parent) still refers to the exact
/// non-symlink directory object authorized for `expected.peer_uid`.
/// Fails closed with a typed [`InitPermissionDenied`] error so callers can
/// surface `ErrorCode::PermissionDenied` via `downcast_ref`.
pub fn verify_init_target_identity(
    path: &Path,
    expected: &ws_ckpt_common::backend::VerifiedInitTarget,
) -> Result<()> {
    use std::os::unix::fs::MetadataExt;
    let meta = std::fs::symlink_metadata(path).map_err(|e| {
        InitPermissionDenied(format!(
            "cannot inspect workspace {:?} before migration: {e}",
            path
        ))
    })?;
    if meta.file_type().is_symlink() {
        return Err(InitPermissionDenied(format!(
            "workspace {:?} became a symlink before migration",
            path
        ))
        .into());
    }
    if meta.uid() != expected.peer_uid
        || meta.dev() != expected.target_dev
        || meta.ino() != expected.target_ino
    {
        return Err(InitPermissionDenied(format!(
            "workspace {:?} changed ownership or inode before migration",
            path
        ))
        .into());
    }
    if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
        let parent_meta = std::fs::symlink_metadata(parent).map_err(|e| {
            InitPermissionDenied(format!(
                "cannot inspect parent directory of {:?} before migration: {e}",
                path
            ))
        })?;
        if parent_meta.file_type().is_symlink() || parent_meta.uid() != expected.peer_uid {
            return Err(InitPermissionDenied(format!(
                "parent directory of {:?} became a symlink or changed ownership before migration",
                path
            ))
            .into());
        }
        if let (Some(exp_dev), Some(exp_ino)) = (expected.parent_dev, expected.parent_ino) {
            if parent_meta.dev() != exp_dev || parent_meta.ino() != exp_ino {
                return Err(InitPermissionDenied(format!(
                    "parent directory of {:?} changed inode before migration",
                    path
                ))
                .into());
            }
        }
    } else if expected.parent_dev.is_some() || expected.parent_ino.is_some() {
        return Err(InitPermissionDenied(format!(
            "workspace {:?} has no parent directory before migration",
            path
        ))
        .into());
    }
    Ok(())
}

/// Verify immediately after `resolve_symlink_path()` that the resolved path
/// still matches the exact authorized canonical path and inode identity before
/// any subvolume creation or rename occurs.
pub fn verify_resolved_init_target(
    resolved: &Path,
    expected: &ws_ckpt_common::backend::VerifiedInitTarget,
) -> Result<()> {
    if resolved != expected.canonical_path {
        return Err(InitPermissionDenied(format!(
            "resolved workspace path {:?} diverged from authorized target {:?}",
            resolved, expected.canonical_path
        ))
        .into());
    }
    verify_init_target_identity(resolved, expected)
}

/// Verify immediately after `rename(original, backup)` that the moved backup
/// directory is still the exact non-symlink inode authorized for
/// `expected.peer_uid` before any `cp`/`rsync` data migration runs.
pub fn verify_moved_backup_identity(
    backup_path: &Path,
    expected: &ws_ckpt_common::backend::VerifiedInitTarget,
) -> Result<()> {
    use std::os::unix::fs::MetadataExt;
    let meta = std::fs::symlink_metadata(backup_path).map_err(|e| {
        InitPermissionDenied(format!(
            "cannot inspect moved backup {:?} before migration: {e}",
            backup_path
        ))
    })?;
    if meta.file_type().is_symlink()
        || meta.uid() != expected.peer_uid
        || meta.dev() != expected.target_dev
        || meta.ino() != expected.target_ino
    {
        return Err(InitPermissionDenied(format!(
            "moved backup {:?} changed ownership or inode before migration",
            backup_path
        ))
        .into());
    }
    Ok(())
}

/// init_workspace backup path (#673).
pub fn backup_path_for(original_path: &str) -> String {
    format!("{}.pre-init-bak", original_path.trim_end_matches('/'))
}

/// A validated, symlink-free parent directory descriptor pinning a workspace
/// entry and its `.pre-init-bak` sibling so root-daemon init and backup
/// recovery operations cannot be redirected by ancestor symlink swaps or
/// parent rename/recreation races.
pub(crate) struct PinnedParent {
    fd: OwnedFd,
    parent_path: PathBuf,
    parent_identity: DirIdentity,
    ws_name: OsString,
    backup_name: OsString,
    backup_display: String,
    original_display: String,
}

/// Ownership token carrying the pinned parent descriptor and the verified
/// backup directory identity from step 3 into migration, publication, backup
/// removal, and failure cleanup.
pub(crate) struct PinnedInitBackup {
    parent: Arc<PinnedParent>,
    identity: DirIdentity,
}

impl PinnedInitBackup {
    pub(crate) fn new(parent: Arc<PinnedParent>, identity: DirIdentity) -> Self {
        Self { parent, identity }
    }
}

impl PinnedParent {
    pub(crate) fn open_for_workspace(original_path: &str) -> Result<Self> {
        let trimmed = original_path.trim_end_matches('/');
        let path = Path::new(trimmed);
        let parent = path
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .with_context(|| format!("workspace path {original_path:?} has no parent directory"))?;
        let ws_name = path
            .file_name()
            .with_context(|| format!("workspace path {original_path:?} has no file name"))?
            .to_os_string();
        let mut backup_name = ws_name.clone();
        backup_name.push(".pre-init-bak");
        let fd = open_nofollow_dir(parent)?;
        let parent_identity = dir_identity_from_fd(fd.as_fd())
            .with_context(|| format!("failed to inspect parent directory {parent:?}"))?;
        Ok(Self {
            fd,
            parent_path: parent.to_path_buf(),
            parent_identity,
            ws_name,
            backup_name,
            backup_display: backup_path_for(original_path),
            original_display: trimmed.to_string(),
        })
    }

    pub(crate) fn backup_path(&self) -> &str {
        &self.backup_display
    }

    /// Re-walk `self.parent_path` from `/` with `O_DIRECTORY | O_NOFOLLOW` and
    /// confirm it still resolves to our pinned parent directory inode/handle.
    pub(crate) fn verify_parent_path_unchanged(&self) -> Result<()> {
        let current_fd = open_nofollow_dir(&self.parent_path).with_context(|| {
            format!(
                "parent directory {:?} changed or became invalid during init; aborting so original backup is preserved",
                self.parent_path
            )
        })?;
        let current = dir_identity_from_fd(current_fd.as_fd()).with_context(|| {
            format!(
                "failed to verify parent directory identity at {:?}",
                self.parent_path
            )
        })?;
        if !dir_identity_matches(&current, &self.parent_identity) {
            bail!(
                "parent directory {:?} was replaced during init; aborting so original backup is preserved",
                self.parent_path
            );
        }
        Ok(())
    }

    /// Open the workspace directory without following symlinks and return its
    /// `(uid, gid, DirIdentity)` from that single file descriptor so ownership
    /// and identity describe the exact same object before `rename_noreplace_at`.
    pub(crate) fn inspect_original_dir(&self) -> Result<(u32, u32, DirIdentity)> {
        let raw_fd = openat(
            Some(self.fd.as_raw_fd()),
            self.ws_name.as_os_str(),
            OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
            Mode::empty(),
        )
        .map_err(|e| {
            anyhow::Error::new(e).context(format!(
                "original workspace path {:?} is not a real directory",
                self.original_display
            ))
        })?;
        // SAFETY: `openat` just returned a newly created owned file descriptor.
        let dir_fd = unsafe { OwnedFd::from_raw_fd(raw_fd) };
        let st = fstat(dir_fd.as_raw_fd()).with_context(|| {
            format!(
                "failed to inspect original workspace directory {:?}",
                self.original_display
            )
        })?;
        let identity = dir_identity_from_fd(dir_fd.as_fd()).with_context(|| {
            format!(
                "failed to capture identity for original workspace directory {:?}",
                self.original_display
            )
        })?;
        Ok((st.st_uid, st.st_gid, identity))
    }

    /// Open `.pre-init-bak` relative to the pinned parent fd with
    /// `O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC` and return both the
    /// open descriptor and its verified `DirIdentity`.
    pub(crate) fn open_backup_dir(&self) -> Result<(OwnedFd, DirIdentity)> {
        let raw_fd = openat(
            Some(self.fd.as_raw_fd()),
            self.backup_name.as_os_str(),
            OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
            Mode::empty(),
        )
        .map_err(|e| {
            anyhow::Error::new(e).context(format!(
                "backup path {:?} is missing or not a real directory",
                self.backup_display
            ))
        })?;
        // SAFETY: `openat` just returned a newly created owned file descriptor.
        let dir_fd = unsafe { OwnedFd::from_raw_fd(raw_fd) };
        let identity = dir_identity_from_fd(dir_fd.as_fd())
            .with_context(|| format!("failed to inspect backup {:?}", self.backup_display))?;
        Ok((dir_fd, identity))
    }

    /// Open `.pre-init-bak` relative to `self.fd` and verify its `(dev, ino, handle)`
    /// still matches `expected`, failing closed if replaced or removed.
    pub(crate) fn open_verified_backup_fd(
        &self,
        expected: &DirIdentity,
        action: &str,
    ) -> Result<OwnedFd> {
        let (dir_fd, current) = self.open_backup_dir().with_context(|| {
            format!(
                "backup {:?} was replaced or removed during init; refusing to {action}",
                self.backup_display
            )
        })?;
        if !dir_identity_matches(&current, expected) {
            bail!(
                "backup {:?} was replaced during init; refusing to {action}",
                self.backup_display
            );
        }
        Ok(dir_fd)
    }

    pub(crate) fn verify_backup_identity(&self, expected: &DirIdentity) -> Result<()> {
        let _ = self.open_verified_backup_fd(expected, "continue with backup")?;
        Ok(())
    }

    pub(crate) fn rename_original_to_backup(&self) -> Result<()> {
        rename_noreplace_at(
            self.fd.as_fd(),
            self.ws_name.as_os_str(),
            self.backup_name.as_os_str(),
        )
        .with_context(|| {
            format!(
                "failed to rename original directory {:?} to backup {:?}",
                self.original_display, self.backup_display
            )
        })
    }

    pub(crate) fn symlink_original_to_subvol(&self, subvol_path: &Path) -> Result<()> {
        symlinkat(
            subvol_path,
            Some(self.fd.as_raw_fd()),
            self.ws_name.as_os_str(),
        )
        .with_context(|| format!("failed to create symlink at {:?}", self.original_display))
    }

    pub(crate) fn verify_original_symlink(&self, subvol_path: &Path) -> Result<()> {
        let link_target = readlinkat(Some(self.fd.as_raw_fd()), self.ws_name.as_os_str())
            .context("symlink verification failed: cannot read link")?;
        if Path::new(&link_target) != subvol_path {
            bail!(
                "symlink verification failed: expected {:?}, got {:?}",
                subvol_path,
                link_target
            );
        }
        Ok(())
    }

    pub(crate) fn remove_verified_backup_tree(&self, expected: &DirIdentity) -> Result<()> {
        let (_fd, current) = self.open_backup_dir()?;
        if !dir_identity_matches(&current, expected) {
            bail!(
                "refusing to remove replaced backup {:?}",
                self.backup_display
            );
        }
        // Retire the backup name before deleting anything: orphan recovery treats
        // whatever carries it as a complete copy, so it must never be half deleted.
        let discard = OsString::from(format!("{DISCARD_PREFIX}{}", expected.ino));
        rename_noreplace_at(self.fd.as_fd(), self.backup_name.as_os_str(), &discard)
            .with_context(|| format!("failed to retire backup {:?}", self.backup_display))?;
        remove_verified_dir_all_at(self.fd.as_fd(), &discard, expected)
            .with_context(|| format!("failed to remove retired backup {discard:?}"))
    }

    /// Retired backups next to the workspace whose deletion never finished.
    fn retired_backups(&self) -> Result<Vec<PathBuf>> {
        let raw = openat(
            Some(self.fd.as_raw_fd()),
            ".",
            OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_CLOEXEC,
            Mode::empty(),
        )?;
        // SAFETY: `openat` just returned a newly created owned file descriptor.
        let entries = read_dir_entries_fd(unsafe { OwnedFd::from_raw_fd(raw) })?;
        Ok(entries
            .into_iter()
            .filter(|(name, _)| {
                name.as_encoded_bytes()
                    .starts_with(DISCARD_PREFIX.as_bytes())
            })
            .map(|(name, _)| self.parent_path.join(name))
            .collect())
    }
}

/// Copy contents of the verified `backup_fd` into `subvol_path` using
/// `cp -a --reflink=always -- . <subvol_path>` with `pre_exec` `fchdir(backup_fd)`,
/// physically anchoring the copy source to the validated backup inode.
pub(crate) async fn migrate_backup_fd_reflink(
    backup_fd: OwnedFd,
    subvol_path: &Path,
) -> Result<()> {
    let raw_backup_fd = backup_fd.as_raw_fd();
    let mut cmd = Command::new("cp");
    cmd.args(["-a", "--reflink=always", "--", "."])
        .arg(subvol_path)
        .kill_on_drop(true);
    // SAFETY: `fchdir` is async-signal-safe and `raw_backup_fd` stays open in
    // the parent until `spawn()` finishes; `O_CLOEXEC` closes it on `execve`
    // while preserving the child's pinned CWD.
    unsafe {
        cmd.pre_exec(move || {
            if libc::fchdir(raw_backup_fd) != 0 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let mut child = cmd.spawn().context("failed to run cp --reflink")?;
    drop(backup_fd);
    let status = child
        .wait()
        .await
        .context("failed to wait for cp --reflink")?;
    if !status.success() {
        bail!("cp --reflink failed with exit code: {:?}", status.code());
    }
    Ok(())
}

/// Copy contents of the verified `backup_fd` into `subvol_path` using
/// `rsync -aHAX --sparse -- ./ <subvol_path>` with `pre_exec` `fchdir(backup_fd)`,
/// physically anchoring the copy source to the validated backup inode.
pub(crate) async fn migrate_backup_fd_rsync(backup_fd: OwnedFd, subvol_path: &Path) -> Result<()> {
    let raw_backup_fd = backup_fd.as_raw_fd();
    let mut cmd = Command::new("rsync");
    cmd.args(["-aHAX", "--sparse", "--", "./"])
        .arg(subvol_path)
        .kill_on_drop(true);
    // SAFETY: `fchdir` is async-signal-safe and `raw_backup_fd` stays open in
    // the parent until `spawn()` finishes; `O_CLOEXEC` closes it on `execve`
    // while preserving the child's pinned CWD.
    unsafe {
        cmd.pre_exec(move || {
            if libc::fchdir(raw_backup_fd) != 0 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let mut child = cmd.spawn().context("failed to run rsync")?;
    drop(backup_fd);
    let status = child.wait().await.context("failed to wait for rsync")?;
    if !status.success() {
        bail!("rsync failed with exit code: {:?}", status.code());
    }
    Ok(())
}

fn open_pinned_orphan(
    raw_workspace: &str,
    peer_uid: Option<u32>,
    allow_missing_parent: bool,
) -> Result<Option<(PinnedParent, Option<libc::stat>)>> {
    let deny = |msg: String| -> anyhow::Error { InitPermissionDenied(msg).into() };
    let trimmed = raw_workspace.trim_end_matches('/');
    if let Some(uid) = peer_uid {
        let path = Path::new(trimmed);
        if trimmed.is_empty()
            || !path.is_absolute()
            || trimmed.ends_with("/.")
            || path
                .components()
                .any(|c| matches!(c, std::path::Component::ParentDir))
        {
            return Err(deny(format!(
                "non-root caller uid {uid} may not use non-canonical workspace path {raw_workspace:?}"
            )));
        }
    }
    let pinned = match PinnedParent::open_for_workspace(raw_workspace) {
        Ok(p) => p,
        Err(e) if allow_missing_parent && e.downcast_ref::<Errno>() == Some(&Errno::ENOENT) => {
            return Ok(None)
        }
        Err(e) if peer_uid.is_some() => return Err(deny(format!("{e:#}"))),
        Err(e) => return Err(e),
    };
    if let Some(uid) = peer_uid {
        let parent_st = fstat(pinned.fd.as_raw_fd()).map_err(|e| {
            deny(format!(
                "cannot inspect parent {:?}: {e}",
                pinned.parent_path
            ))
        })?;
        if parent_st.st_uid != uid {
            return Err(deny(format!(
                "caller uid {uid} does not own parent directory {:?}",
                pinned.parent_path
            )));
        }
        let raw_fd = Some(pinned.fd.as_raw_fd());
        match fstatat(
            raw_fd,
            pinned.ws_name.as_os_str(),
            AtFlags::AT_SYMLINK_NOFOLLOW,
        ) {
            Ok(st) if SFlag::from_bits_truncate(st.st_mode).contains(SFlag::S_IFLNK) => {
                return Err(deny(format!(
                    "non-root caller uid {uid} may not use symlink workspace path {raw_workspace:?}"
                )));
            }
            Ok(st) if st.st_uid != uid => {
                return Err(deny(format!(
                    "caller uid {uid} does not own workspace {raw_workspace:?}"
                )));
            }
            Ok(_) | Err(Errno::ENOENT) => {}
            Err(e) => return Err(deny(format!("cannot inspect {raw_workspace:?}: {e}"))),
        }
    }
    let backup_st = match fstatat(
        Some(pinned.fd.as_raw_fd()),
        pinned.backup_name.as_os_str(),
        AtFlags::AT_SYMLINK_NOFOLLOW,
    ) {
        Ok(st) => {
            if let Some(uid) = peer_uid {
                let ft = SFlag::from_bits_truncate(st.st_mode);
                if st.st_uid != uid || ft.contains(SFlag::S_IFLNK) || !ft.contains(SFlag::S_IFDIR) {
                    return Err(deny(format!(
                        "caller uid {uid} is not authorized for orphan backup {:?}",
                        pinned.backup_display
                    )));
                }
            }
            Some(st)
        }
        Err(Errno::ENOENT) => None,
        Err(e) if peer_uid.is_some() => {
            return Err(deny(format!(
                "cannot inspect {:?}: {e}",
                pinned.backup_display
            )));
        }
        Err(e) => return Err(anyhow::Error::new(e)),
    };
    Ok(Some((pinned, backup_st)))
}

pub(crate) fn authorize_unregistered_path(
    raw_workspace: &str,
    peer_uid: u32,
) -> std::result::Result<(), String> {
    open_pinned_orphan(raw_workspace, Some(peer_uid), true)
        .map(|_| ())
        .map_err(|e| {
            e.downcast_ref::<InitPermissionDenied>()
                .map(|d| d.0.clone())
                .unwrap_or_else(|| format!("{e:#}"))
        })
}

pub(crate) async fn inspect_orphan_backup_entry(
    original_path: &str,
    peer_uid: Option<u32>,
) -> Result<Option<(u64, u64)>> {
    let orig = original_path.to_string();
    tokio::task::spawn_blocking(move || -> Result<Option<(u64, u64)>> {
        Ok(open_pinned_orphan(&orig, peer_uid, true)?
            .and_then(|(_, st)| st)
            .map(|st| (st.st_dev, st.st_ino)))
    })
    .await
    .context("orphan backup inspect task failed")?
}

/// Log every retired backup left next to `original_path`. A daemon killed while
/// deleting one cannot report it, so the next init does. Call under the init
/// lock, where no deletion can be in progress.
pub(crate) async fn warn_about_retired_backups(original_path: &str) {
    let orig = original_path.to_string();
    let found = tokio::task::spawn_blocking(move || {
        PinnedParent::open_for_workspace(&orig)?.retired_backups()
    })
    .await
    .context("retired backup scan task failed")
    .and_then(|found| found);
    match found {
        Ok(paths) => {
            for path in paths {
                warn!(
                    "{:?} is left over from an interrupted deletion of a pre-init backup; \
                     it may be incomplete, is not used by ws-ckpt, and can be removed by hand",
                    path
                );
            }
        }
        Err(e) => debug!("cannot look for retired backups near {original_path:?}: {e:#}"),
    }
}

/// Restore a backup only when no previous subvolume can contain newer data.
/// Call before creating storage and outside cleanup for the current init.
pub async fn recover_orphan_backup(
    original_path: &str,
    subvol_path: &Path,
    peer_uid: Option<u32>,
) -> Result<()> {
    let orig = original_path.to_string();
    let backup_exists = tokio::task::spawn_blocking(move || -> Result<bool> {
        Ok(open_pinned_orphan(&orig, peer_uid, peer_uid.is_some())?
            .and_then(|(_, st)| st)
            .is_some())
    })
    .await
    .context("orphan backup check task failed")??;
    if !backup_exists {
        return Ok(());
    }
    let subvol_exists = match tokio::fs::symlink_metadata(subvol_path).await {
        Ok(_) => true,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => false,
        Err(e) => return Err(e.into()),
    };
    if subvol_exists {
        bail!(
            "found orphan backup {:?} and existing subvolume {:?} from an interrupted prior init. \
             Run `ws-ckpt recover -w {:?} --force` to restore the original backup; \
             the potentially partial or newer subvolume is retained for inspection",
            backup_path_for(original_path),
            subvol_path,
            original_path
        );
    }
    restore_orphan_backup(original_path, peer_uid).await
}

/// Restore the complete pre-init backup without deleting any migrated storage.
/// Refuse occupied destinations so both versions of user data survive.
pub async fn restore_orphan_backup(original_path: &str, peer_uid: Option<u32>) -> Result<()> {
    let orig = original_path.to_string();
    tokio::task::spawn_blocking(move || -> Result<()> {
        let (pinned, backup_st) =
            open_pinned_orphan(&orig, peer_uid, false)?.expect("allow_missing_parent is false");
        let backup_st =
            backup_st.ok_or_else(|| std::io::Error::from_raw_os_error(libc::ENOENT))?;
        if peer_uid.is_none() {
            let backup_ft = SFlag::from_bits_truncate(backup_st.st_mode);
            if backup_ft.contains(SFlag::S_IFLNK) || !backup_ft.contains(SFlag::S_IFDIR) {
                bail!(
                    "orphan backup {:?} is not a regular directory",
                    pinned.backup_display
                );
            }
        }
        match fstatat(
            Some(pinned.fd.as_raw_fd()),
            pinned.ws_name.as_os_str(),
            AtFlags::AT_SYMLINK_NOFOLLOW,
        ) {
            Ok(st) => {
                let ft = SFlag::from_bits_truncate(st.st_mode);
                if let Some(uid) = peer_uid {
                    if ft.contains(SFlag::S_IFLNK) || st.st_uid != uid {
                        return Err(InitPermissionDenied(format!(
                            "caller uid {uid} is not authorized to replace {:?}",
                            orig
                        ))
                        .into());
                    }
                }
                if ft.contains(SFlag::S_IFLNK) {
                    unlinkat(
                        Some(pinned.fd.as_raw_fd()),
                        pinned.ws_name.as_os_str(),
                        UnlinkatFlags::NoRemoveDir,
                    )
                    .map_err(std::io::Error::from)?;
                } else if ft.contains(SFlag::S_IFDIR) {
                    if !dir_is_empty_at(pinned.fd.as_fd(), pinned.ws_name.as_os_str())? {
                        bail!(
                            "found orphan backup {:?} but {:?} is a non-empty directory; refusing to overwrite user data. Inspect both locations and move or remove the destination before retrying",
                            pinned.backup_display,
                            orig
                        );
                    }
                    unlinkat(
                        Some(pinned.fd.as_raw_fd()),
                        pinned.ws_name.as_os_str(),
                        UnlinkatFlags::RemoveDir,
                    )
                    .map_err(std::io::Error::from)?;
                } else {
                    bail!("cannot restore backup: {:?} is an unexpected file type", orig);
                }
            }
            Err(Errno::ENOENT) => {}
            Err(e) => return Err(std::io::Error::from(e).into()),
        }
        rename_noreplace_at(
            pinned.fd.as_fd(),
            pinned.backup_name.as_os_str(),
            pinned.ws_name.as_os_str(),
        )
        .with_context(|| {
            format!(
                "failed to restore orphan backup {:?} -> {:?}",
                pinned.backup_display, orig
            )
        })
    })
    .await
    .context("orphan backup restore task failed")?
}

/// Roll back a failed init_workspace while carrying the pinned parent fd and
/// verified backup identity from step 3, so cleanup restores the exact backup
/// directory even if the parent path changed while migration was running.
pub(crate) async fn cleanup_init_storage_pinned(
    original_path: &str,
    subvol_path: &Path,
    snap_dir: &Path,
    owned_backup: Option<PinnedInitBackup>,
    fs_root: &Path,
) {
    if let Some(backup) = owned_backup {
        restore_original_from_backup_pinned(original_path, subvol_path, backup).await;
    } else {
        cleanup_leftover_symlink(original_path, subvol_path, None).await;
    }
    cleanup_init_subvol_and_snaps(subvol_path, snap_dir, fs_root).await;
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum SubvolSymlinkCleanup {
    Removed,
    Absent,
    Preserved,
}

/// Unlink `pinned.ws_name` only when `readlinkat` returns raw bytes equal to
/// `subvol_path`. Foreign or unreadable symlinks are preserved and logged
/// (subject to the inherent POSIX `readlinkat`-to-`unlinkat` race window if a
/// concurrent writer mutates the parent directory).
fn unlink_if_symlink_targets_subvol(
    pinned: &PinnedParent,
    subvol_path: &Path,
    orig: &str,
) -> SubvolSymlinkCleanup {
    let st = match fstatat(
        Some(pinned.fd.as_raw_fd()),
        pinned.ws_name.as_os_str(),
        AtFlags::AT_SYMLINK_NOFOLLOW,
    ) {
        Ok(st) => st,
        Err(Errno::ENOENT) => return SubvolSymlinkCleanup::Absent,
        Err(e) => {
            warn!(
                "cleanup: failed to stat entry {} ({}); preserving entry",
                orig, e
            );
            return SubvolSymlinkCleanup::Preserved;
        }
    };
    if !SFlag::from_bits_truncate(st.st_mode).contains(SFlag::S_IFLNK) {
        return SubvolSymlinkCleanup::Preserved;
    }
    let link_target = match readlinkat(Some(pinned.fd.as_raw_fd()), pinned.ws_name.as_os_str()) {
        Ok(target) => target,
        Err(Errno::ENOENT) => return SubvolSymlinkCleanup::Absent,
        Err(e) => {
            warn!(
                "cleanup: failed to read symlink {} ({}); preserving entry",
                orig, e
            );
            return SubvolSymlinkCleanup::Preserved;
        }
    };
    if link_target.as_os_str() != subvol_path.as_os_str() {
        warn!(
            "cleanup: preserving foreign symlink {} -> {:?} (expected {:?})",
            orig, link_target, subvol_path
        );
        return SubvolSymlinkCleanup::Preserved;
    }
    match unlinkat(
        Some(pinned.fd.as_raw_fd()),
        pinned.ws_name.as_os_str(),
        UnlinkatFlags::NoRemoveDir,
    ) {
        Ok(()) => SubvolSymlinkCleanup::Removed,
        Err(Errno::ENOENT) => SubvolSymlinkCleanup::Absent,
        Err(e) => {
            warn!("cleanup: failed to unlink symlink {} ({})", orig, e);
            SubvolSymlinkCleanup::Preserved
        }
    }
}

async fn cleanup_leftover_symlink(
    original_path: &str,
    subvol_path: &Path,
    pinned: Option<Arc<PinnedParent>>,
) {
    let orig = original_path.to_string();
    let subvol = subvol_path.to_path_buf();
    let _ = tokio::task::spawn_blocking(move || {
        let pinned = match pinned {
            Some(p) => p,
            None => match PinnedParent::open_for_workspace(&orig) {
                Ok(p) => Arc::new(p),
                Err(_) => return,
            },
        };
        let _ = unlink_if_symlink_targets_subvol(&pinned, &subvol, &orig);
    })
    .await;
}

async fn cleanup_init_subvol_and_snaps(subvol_path: &Path, snap_dir: &Path, fs_root: &Path) {
    let _ = tokio::fs::remove_dir_all(snap_dir).await;
    // Space-aware (#3053): the half-migrated subvolume can hold substantial
    // rsync'd data, and the trigger chain for this cleanup is often "backend
    // full → init fails with ENOSPC" — i.e. exactly the regime where a plain
    // async delete strands a cleaner-stalled zombie.
    if let Err(e) = delete_subvolume_space_aware(subvol_path, fs_root).await {
        error!("cleanup: failed to delete subvolume: {}", e);
    }
}

/// Rename our verified `.pre-init-bak` back over original_path using the pinned
/// parent fd; foreign data (including foreign symlinks) at original is preserved.
async fn restore_original_from_backup_pinned(
    original_path: &str,
    subvol_path: &Path,
    owned_backup: PinnedInitBackup,
) {
    let orig = original_path.to_string();
    let subvol = subvol_path.to_path_buf();
    let _ = tokio::task::spawn_blocking(move || {
        let pinned = owned_backup.parent;
        let expected_identity = owned_backup.identity;
        match pinned.open_backup_dir() {
            Ok((_fd, current_identity)) => {
                if !dir_identity_matches(&current_identity, &expected_identity) {
                    error!(
                        "cleanup: backup {:?} identity no longer matches original backup; aborting restore",
                        pinned.backup_display
                    );
                    return;
                }
            }
            Err(e) => {
                let missing = fstatat(
                    Some(pinned.fd.as_raw_fd()),
                    pinned.backup_name.as_os_str(),
                    AtFlags::AT_SYMLINK_NOFOLLOW,
                )
                .is_err_and(|err| err == Errno::ENOENT);
                if missing {
                    warn!(
                        "cleanup: backup {:?} unexpectedly missing; checking leftover symlink at {}",
                        pinned.backup_display, orig
                    );
                    let _ = unlink_if_symlink_targets_subvol(&pinned, &subvol, &orig);
                } else {
                    error!(
                        "cleanup: refusing to restore backup {:?}: {e:#}",
                        pinned.backup_display
                    );
                }
                return;
            }
        }

        if let Ok(st) = fstatat(
            Some(pinned.fd.as_raw_fd()),
            pinned.ws_name.as_os_str(),
            AtFlags::AT_SYMLINK_NOFOLLOW,
        ) {
            let ft = SFlag::from_bits_truncate(st.st_mode);
            if ft.contains(SFlag::S_IFLNK) {
                if unlink_if_symlink_targets_subvol(&pinned, &subvol, &orig)
                    == SubvolSymlinkCleanup::Preserved
                {
                    error!(
                        "cleanup: refusing to replace symlink at {}; backup {:?} retained for manual recovery",
                        orig, pinned.backup_display
                    );
                    return;
                }
            } else if ft.contains(SFlag::S_IFDIR) {
                let _ = unlinkat(
                    Some(pinned.fd.as_raw_fd()),
                    pinned.ws_name.as_os_str(),
                    UnlinkatFlags::RemoveDir,
                );
            }
        }

        match rename_noreplace_at(
            pinned.fd.as_fd(),
            pinned.backup_name.as_os_str(),
            pinned.ws_name.as_os_str(),
        ) {
            Ok(()) => info!("cleanup: restored {} from backup", orig),
            Err(e) => error!(
                "cleanup: failed to restore {:?} -> {:?}: {:#}; backup retained for manual recovery",
                pinned.backup_display, orig, e
            ),
        }
    })
    .await;
}

/// Ensure the current kernel can mount btrfs.
///
/// Checks `/proc/filesystems`; if absent, tries `modprobe btrfs` once and rechecks.
/// Fails with an actionable message pointing at kernel-modules-extra / CONFIG_BTRFS_FS.
pub async fn ensure_btrfs_support() -> Result<()> {
    if proc_filesystems_has_btrfs().await? {
        return Ok(());
    }

    // Best-effort modprobe; exit code is ignored, the recheck is authoritative.
    let _ = Command::new("modprobe").arg("btrfs").status().await;

    if proc_filesystems_has_btrfs().await? {
        info!("Loaded btrfs kernel module");
        return Ok(());
    }

    bail!(
        "Kernel does not support btrfs (no entry in /proc/filesystems and \
         `modprobe btrfs` did not register the module). Install the matching \
         kernel-modules-extra package or rebuild the kernel with CONFIG_BTRFS_FS, \
         then restart the systemd service (`systemctl restart ws-ckpt`) or the \
         ws-ckpt daemon container."
    );
}

/// True if `btrfs` is listed in `/proc/filesystems`.
async fn proc_filesystems_has_btrfs() -> Result<bool> {
    let file = File::open("/proc/filesystems")
        .await
        .context("Failed to open /proc/filesystems")?;
    let mut reader = BufReader::new(file).lines();
    while let Some(line) = reader.next_line().await? {
        // Line format: "<fstype>" or "nodev <fstype>"; fs name is always the last token.
        if line.split_whitespace().last() == Some("btrfs") {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Resolve a path that may be a symlink to its real (canonical) path.
/// If the path is a symlink, it is resolved via `canonicalize`.
/// If the path does not exist or is not a symlink, it is returned as-is.
pub async fn resolve_symlink_path(path: &str) -> Result<PathBuf> {
    let p = Path::new(path);
    match tokio::fs::symlink_metadata(p).await {
        Ok(meta) if meta.file_type().is_symlink() => {
            let resolved = tokio::fs::canonicalize(p)
                .await
                .with_context(|| format!("failed to resolve workspace symlink: {}", path))?;
            info!(
                "resolved workspace symlink: {} -> {}",
                path,
                resolved.display()
            );
            Ok(resolved)
        }
        _ => Ok(PathBuf::from(path)),
    }
}

/// Create a new btrfs subvolume at the given path
pub async fn create_subvolume(path: &Path) -> Result<()> {
    info!("creating btrfs subvolume: {}", path.display());
    let output = Command::new("btrfs")
        .args(["subvolume", "create"])
        .arg(path)
        .output()
        .await
        .context("failed to execute btrfs subvolume create")?;

    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        error!("btrfs subvolume create failed: {}", stderr);
        bail!("btrfs subvolume create failed: {}", stderr.trim());
    }
    info!("subvolume created: {}", path.display());
    Ok(())
}

/// Create a btrfs snapshot
/// If readonly=true, creates a readonly snapshot (-r flag)
pub async fn create_snapshot(src: &Path, dst: &Path, readonly: bool) -> Result<()> {
    info!(
        "creating snapshot: {} -> {} (readonly={})",
        src.display(),
        dst.display(),
        readonly
    );
    let mut cmd = Command::new("btrfs");
    cmd.arg("subvolume").arg("snapshot");
    if readonly {
        cmd.arg("-r");
    }
    cmd.arg(src).arg(dst);

    let output = cmd
        .output()
        .await
        .context("failed to execute btrfs subvolume snapshot")?;

    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        error!("btrfs snapshot failed: {}", stderr);
        bail!("btrfs snapshot failed: {}", stderr.trim());
    }
    info!("snapshot created: {}", dst.display());
    Ok(())
}

/// Delete a btrfs subvolume
pub async fn delete_subvolume(path: &Path) -> Result<()> {
    info!("deleting btrfs subvolume: {}", path.display());
    let output = Command::new("btrfs")
        .args(["subvolume", "delete"])
        .arg(path)
        .output()
        .await
        .context("failed to execute btrfs subvolume delete")?;

    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        error!("btrfs subvolume delete failed: {}", stderr);
        bail!("btrfs subvolume delete failed: {}", stderr.trim());
    }
    info!("subvolume deleted: {}", path.display());
    Ok(())
}

/// Check path existence without hiding filesystem errors as absence.
async fn path_exists_fallible(path: &Path) -> Result<bool> {
    match tokio::fs::symlink_metadata(path).await {
        Ok(_) => Ok(true),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(e).with_context(|| format!("failed to inspect path {}", path.display())),
    }
}

// ────────────────────────────────────────────────────────────────────────────
// Space-aware deletion & zombie subvolume handling (issue #3053)
//
// `btrfs subvolume delete` is asynchronous: it only queues the subvolume for
// removal, and the kernel cleaner thread frees the extents later. Under
// ENOSPC the cleaner cannot make progress, so deleted subvolumes become
// zombies (`btrfs subvolume list -d` shows `top level 0 path DELETED`) that
// pin all backend space. Because the daemon reuses the existing mount across
// restarts (by design, #2809), no mount cycle ever
// kicks the cleaner, and the space stays pinned until an operator manually
// umounts.
//
// Crucially, `btrfs subvolume sync` does NOT kick the cleaner: in
// btrfs-progs 6.1.2 it is a pure poll loop (`wait_for_subvolume_cleaning`
// in cmds/subvolume.c — a subvolume-info ioctl plus `sleep(1)` per round,
// no commit, no ioctl that would wake the cleaner thread). Waking the
// cleaner is a side effect of committing a transaction, i.e. of
// `btrfs filesystem sync`. Waiting before kicking would just burn the
// timeout while a stalled cleaner stays asleep.
//
// The helpers below (a) gate deletions on backend fullness and, when the
// backend is nearly full, kick the cleaner with a commit BEFORE waiting on a
// bounded `btrfs subvolume sync`, then commit again so reclaimed space
// becomes visible, and (b) detect and drain pre-existing zombies at
// bootstrap.
// ────────────────────────────────────────────────────────────────────────────

/// Backend usage percentage at which subvolume deletion switches to the
/// guarded path (delete + commit to kick the cleaner + bounded `btrfs
/// subvolume sync` wait + commit to publish the freed space).
pub const FS_DELETE_GUARD_THRESHOLD_PERCENT: f64 = 95.0;

/// Timeout for the post-delete `btrfs subvolume sync` on the guarded path.
/// Bounds the extra latency a rollback/cleanup pays when the backend is full.
pub const DELETE_SYNC_TIMEOUT: Duration = Duration::from_secs(30);

/// Timeout for a BATCH guarded delete's single multi-id `btrfs subvolume
/// sync`. The whole batch shares ONE kick + ONE wait + ONE visibility commit,
/// so the worst-case added latency stays constant in batch size (#3053
/// review P1-c); the larger budget accounts for the cleaner dropping several
/// subvolumes sequentially.
pub const BATCH_DELETE_SYNC_TIMEOUT: Duration = Duration::from_secs(120);

/// Timeout for the bootstrap zombie sweep's `btrfs subvolume sync`. Longer
/// than the delete-path timeout: draining happens once at startup and the
/// backend is already in a degraded state when zombies exist.
pub const BOOTSTRAP_ZOMBIE_SWEEP_TIMEOUT: Duration = Duration::from_secs(60);

/// Timeout for each transaction commit (`btrfs filesystem sync`) on the
/// guarded paths — both the pre-wait cleaner kick and the post-reclaim
/// visibility commit.
pub const COMMIT_SYNC_TIMEOUT: Duration = Duration::from_secs(30);

/// Commit the current transaction (`btrfs filesystem sync`), best-effort.
///
/// This plays two distinct roles on the guarded paths (#3053):
///
/// 1. **Cleaner kick, BEFORE waiting.** Committing a transaction is what
///    wakes the kernel cleaner thread. `btrfs subvolume sync` does not: in
///    btrfs-progs 6.1.2 it only polls root ids in a sleep loop
///    (`wait_for_subvolume_cleaning`, cmds/subvolume.c). A commit-first
///    ordering is what turns the bounded sync wait into a wait for a cleaner
///    that has actually been started.
/// 2. **Visibility commit, AFTER reclaim.** Freed extents only become
///    visible — and usable — once the transaction commits. Probed
///    empirically on btrfs-progs 6.1/kernel 6.6: between drop and commit,
///    reported free space can even DROP (extents sit pinned pre-commit).
///    Committing after the sync makes reclaimed space immediately available
///    and reflected by `get_usage`/health reporting, without waiting for the
///    next natural commit cycle.
pub async fn commit_filesystem(fs_root: &Path) {
    let spawned = Command::new("btrfs")
        .env("LC_ALL", "C")
        .env("LANG", "C")
        .args(["filesystem", "sync"])
        .arg(fs_root)
        .kill_on_drop(true)
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::piped())
        .spawn();
    match spawned {
        Ok(child) => {
            match tokio::time::timeout(COMMIT_SYNC_TIMEOUT, child.wait_with_output()).await {
                Ok(Ok(out)) if out.status.success() => {}
                Ok(Ok(out)) => warn!(
                    "btrfs filesystem sync on {} failed: {}",
                    fs_root.display(),
                    String::from_utf8_lossy(&out.stderr).trim()
                ),
                Ok(Err(e)) => warn!(
                    "btrfs filesystem sync on {} wait failed: {:#}",
                    fs_root.display(),
                    e
                ),
                Err(_) => warn!(
                    "btrfs filesystem sync on {} timed out after {}s",
                    fs_root.display(),
                    COMMIT_SYNC_TIMEOUT.as_secs()
                ),
            }
        }
        Err(e) => warn!(
            "failed to execute btrfs filesystem sync on {}: {:#}",
            fs_root.display(),
            e
        ),
    }
}

/// Whether the backend filesystem is full enough that async subvolume
/// deletion risks producing cleaner-stalled zombie subvolumes (#3053).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SpaceRisk {
    Low,
    High,
}

/// How far the bootstrap zombie sweep may go on a backend filesystem
/// (#3053 review P1-a). The wait budget lives in the only variant that
/// actually waits, so no caller ever passes a parameter the callee ignores.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ZombieSweepPolicy {
    /// Dedicated loop image: every `list -d` entry is ws-ckpt's own, so the
    /// sweep may block startup on a kick + bounded `subvolume sync` wait +
    /// re-check.
    KickThenWait { wait_timeout: Duration },
    /// Shared host partition (btrfs-base, possibly the root fs): `list -d`
    /// is FILESYSTEM-WIDE and may contain other tools' subvolumes. The sweep
    /// kicks the cleaner (a commit is fs-global and cheap) but never waits —
    /// blocking ws-ckpt startup on entries it does not own is not acceptable,
    /// and all diagnostics must say the listing is fs-wide.
    KickOnly,
}

/// Whether a zombie sweep authoritatively confirmed that no deleted roots remain.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ZombieSweepOutcome {
    /// The dead-root list was successfully observed empty.
    Clear,
    /// Deleted roots remain, or their state could not be verified.
    Unresolved,
}

/// Pure decision: usage percentage at/above the guard threshold ⇒ High.
/// An unreadable capacity (`total == 0`, e.g. `btrfs filesystem usage`
/// output that failed to parse) is UNKNOWN, and unknown must fail CLOSED —
/// see [`assess_space_risk`].
fn space_risk_from_usage(total: u64, used: u64) -> SpaceRisk {
    if total == 0 {
        return SpaceRisk::High;
    }
    let pct = used as f64 / total as f64 * 100.0;
    if pct >= FS_DELETE_GUARD_THRESHOLD_PERCENT {
        SpaceRisk::High
    } else {
        SpaceRisk::Low
    }
}

/// Internal usage details needed for conservative deletion decisions.
#[derive(Debug, PartialEq, Eq)]
struct FilesystemUsage {
    total: u64,
    /// Nominal usage retained for the public health tuple.
    used: u64,
    /// Usage derived from the `Free (estimated)` minimum when available.
    deletion_used: u64,
    metadata_profiles: Vec<(u64, u64)>,
    malformed_usage: bool,
    malformed_metadata_profile: bool,
}

impl FilesystemUsage {
    fn is_unreadable(&self) -> bool {
        self.total == 0
            || self.malformed_usage
            || self.malformed_metadata_profile
            || self.metadata_profiles.is_empty()
    }

    fn deletion_risk(&self) -> SpaceRisk {
        if self.is_unreadable()
            || self
                .metadata_profiles
                .iter()
                .any(|&(size, used)| space_risk_from_usage(size, used) == SpaceRisk::High)
        {
            SpaceRisk::High
        } else {
            space_risk_from_usage(self.total, self.deletion_used)
        }
    }
}

/// Classify the backend's current space risk.
///
/// FAIL-CLOSED: when usage cannot be read (command failure, or output that
/// parses to `total == 0` — e.g. a localized `btrfs filesystem usage` whose
/// field names defeated the parser), the backend is treated as High. The
/// degraded-probe regime is exactly where ENOSPC zombies breed (#3053);
/// silently downgrading to the unguarded path there would re-create the
/// original bug. Fail-closed costs nothing in correctness: the guarded
/// path's sync/commit/re-check steps are all best-effort and can never turn
/// a delete that would have succeeded into a failure — only bounded extra
/// latency and louder logs.
pub async fn assess_space_risk(fs_root: &Path) -> SpaceRisk {
    match get_filesystem_usage_details(fs_root).await {
        Ok(usage) => {
            let risk = usage.deletion_risk();
            if risk == SpaceRisk::High {
                if usage.total == 0 {
                    warn!(
                        "cannot determine backend capacity at {:?} (no usable 'Device size' in \
                         `btrfs filesystem usage` output) — entering guarded delete path \
                         conservatively (fail-closed, #3053)",
                        fs_root
                    );
                } else {
                    warn!(
                        "backend filesystem deletion risk is high at {:?} (conservative usage {} / \
                         {} bytes, or metadata profile full/unreadable at the {:.1}% threshold) — \
                         entering guarded delete path: subvolume deletions will wait on the btrfs \
                         cleaner (ENOSPC zombie risk, #3053)",
                        fs_root,
                        usage.deletion_used,
                        usage.total,
                        FS_DELETE_GUARD_THRESHOLD_PERCENT
                    );
                }
            }
            risk
        }
        Err(e) => {
            warn!(
                "cannot assess backend usage at {:?} before deletion ({:#}) — entering guarded \
                 delete path conservatively (fail-closed, #3053)",
                fs_root, e
            );
            SpaceRisk::High
        }
    }
}

/// Admit one subvolume creation on `fs_root` (#7234). Refuses when deletion
/// would already be guarded (High) or usage cannot be read: new subvolumes
/// there feed the metadata pressure the guarded delete is trying to relieve.
/// Every refusal is a [`CreateAdmissionRefused`] raised before any side effect.
pub async fn ensure_create_allowed(fs_root: &Path) -> Result<()> {
    let result = match get_filesystem_usage_details(fs_root).await {
        Ok(usage) => ensure_usage_allows_create(fs_root, &usage),
        Err(error) => Err(error.context(CreateAdmissionRefused(format!(
            "refusing to create subvolume: cannot assess backend usage at {}",
            fs_root.display()
        )))),
    };
    if let Err(error) = &result {
        warn!(error = %format!("{error:#}"), "subvolume creation refused");
    }
    result
}

fn ensure_usage_allows_create(fs_root: &Path, usage: &FilesystemUsage) -> Result<()> {
    if usage.is_unreadable() {
        return Err(CreateAdmissionRefused(format!(
            "refusing to create subvolume: backend usage at {} is unreadable; check the output of \
             `btrfs filesystem usage -b {}` and retry",
            fs_root.display(),
            fs_root.display()
        ))
        .into());
    }
    if usage.deletion_risk() == SpaceRisk::High {
        return Err(CreateAdmissionRefused(format!(
            "refusing to create subvolume: backend {} data or metadata usage is at/above {:.0}%; \
             delete old checkpoints and retry once space is reclaimed",
            fs_root.display(),
            FS_DELETE_GUARD_THRESHOLD_PERCENT
        ))
        .into());
    }
    Ok(())
}

/// Resolve the btrfs subvolume (root) id of `path` via
/// `btrfs inspect-internal rootid`. Must be called BEFORE deletion — the id
/// is not resolvable once the subvolume is gone.
pub async fn get_subvolume_id(path: &Path) -> Result<u64> {
    let output = Command::new("btrfs")
        .env("LC_ALL", "C")
        .env("LANG", "C")
        .args(["inspect-internal", "rootid"])
        .arg(path)
        .output()
        .await
        .context("failed to execute btrfs inspect-internal rootid")?;
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        bail!(
            "btrfs inspect-internal rootid failed for {}: {}",
            path.display(),
            stderr.trim()
        );
    }
    String::from_utf8_lossy(&output.stdout)
        .trim()
        .parse::<u64>()
        .with_context(|| format!("failed to parse rootid output for {}", path.display()))
}

/// List ids of subvolumes that were deleted but not yet reclaimed by the
/// kernel cleaner ("zombie" subvolumes) on the filesystem containing
/// `fs_root`. These keep pinning backend space until drained (#3053).
pub async fn list_deleted_subvolumes(fs_root: &Path) -> Result<Vec<u64>> {
    let mut command = Command::new("btrfs");
    let output = run_deleted_subvolumes_command(&mut command, fs_root).await?;
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        bail!("btrfs subvolume list -d failed: {}", stderr.trim());
    }
    parse_deleted_subvolume_ids(&String::from_utf8_lossy(&output.stdout))
        .context("failed to parse btrfs subvolume list -d output")
}

async fn run_deleted_subvolumes_command(
    command: &mut Command,
    fs_root: &Path,
) -> Result<std::process::Output> {
    run_read_only_btrfs_command(command, &["subvolume", "list", "-d"], fs_root)
        .await
        .context("failed to execute btrfs subvolume list -d")
}

/// Parse `btrfs subvolume list -d` output and return ids of true zombie
/// subvolumes that are awaiting cleaner reclaim.
///
/// In btrfs-progs, a deleted root makes `resolve_root` fail before assigning
/// `top_id`, so it prints `top level 0 path DELETED`. A live subvolume whose
/// ancestor was deleted can also print `path DELETED`, but retains a non-zero
/// top level. Only `top level 0` therefore identifies a root that can disappear
/// from a `btrfs subvolume sync` wait.
///
/// The `<FS_TREE>/` prefix is added by `filter_full_path`, which `subvolume
/// list` installs only with `-a`; this daemon invokes `list -d` without `-a`.
///
/// ```text
/// ID 259 gen 40 top level 0 path DELETED      ← zombie (included)
/// ID 262 gen 43 top level 256 path DELETED    ← live orphan (excluded)
/// ```
fn parse_deleted_subvolume_ids(output: &str) -> Result<Vec<u64>> {
    let mut ids = Vec::new();
    for (line_number, line) in output.lines().enumerate() {
        if line.trim().is_empty() {
            continue;
        }
        let tokens: Vec<&str> = line.split_whitespace().collect();
        if tokens.first() != Some(&"ID") {
            bail!("unexpected record at line {}: {}", line_number + 1, line);
        }
        let id = tokens
            .get(1)
            .context("missing subvolume id")?
            .parse::<u64>()
            .with_context(|| format!("invalid subvolume id at line {}", line_number + 1))?;
        let top_level = tokens
            .windows(3)
            .find(|w| w[0] == "top" && w[1] == "level")
            .and_then(|w| w[2].parse::<u64>().ok())
            .with_context(|| format!("invalid top level at line {}", line_number + 1))?;
        if top_level == 0 {
            ids.push(id);
        } else if tokens
            .last()
            .is_some_and(|path| path.eq_ignore_ascii_case("DELETED") || path.ends_with("/DELETED"))
        {
            debug!(id, line, "skipping live orphan from deleted-subvolume list");
        }
    }
    Ok(ids)
}

/// Wait (bounded by `timeout`) for the kernel cleaner to finish reclaiming
/// the given deleted subvolumes via `btrfs subvolume sync`.
///
/// NOTE: this only WAITS. btrfs-progs implements `subvolume sync` as a poll
/// loop over subvolume-info ioctls (`wait_for_subvolume_cleaning`); it never
/// wakes the cleaner thread. Callers must kick the cleaner first via
/// [`commit_filesystem`] — waiting before kicking just burns the timeout
/// while a stalled cleaner stays asleep (#3053).
///
/// The child is killed on timeout (`kill_on_drop`) so a stalled cleaner
/// never leaves a lingering process behind. A timeout is not a hard error
/// for the filesystem itself — the cleaner keeps working in the background —
/// callers decide how to report it.
pub async fn sync_subvolume_deletes(fs_root: &Path, ids: &[u64], timeout: Duration) -> Result<()> {
    let mut cmd = Command::new("btrfs");
    cmd.env("LC_ALL", "C")
        .env("LANG", "C")
        .arg("subvolume")
        .arg("sync")
        .arg(fs_root)
        .kill_on_drop(true);
    for id in ids {
        cmd.arg(id.to_string());
    }
    let child = cmd
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .context("failed to execute btrfs subvolume sync")?;

    match tokio::time::timeout(timeout, child.wait_with_output()).await {
        Ok(Ok(out)) if out.status.success() => Ok(()),
        Ok(Ok(out)) => bail!(
            "btrfs subvolume sync failed: {}",
            String::from_utf8_lossy(&out.stderr).trim()
        ),
        Ok(Err(e)) => Err(e).context("failed to wait for btrfs subvolume sync"),
        Err(_) => bail!(
            "btrfs subvolume sync timed out after {}s waiting for the cleaner to reclaim {:?}",
            timeout.as_secs(),
            ids
        ),
    }
}

/// Parse `/proc/mounts` content and return EVERY active mount point of the
/// filesystem containing `path`: longest-prefix match against effective mounts
/// (last stacked entry per mount point) locates the mount holding `path`, then
/// all active mounts sharing that entry's device are collected (octal escapes
/// decoded, result sorted for deterministic messages).
///
/// Collecting the whole device matters because the btrfs cleaner only resets
/// when the LAST mount of the filesystem goes away: umounting one of
/// several points — another subvolume of the same device, a bind mount, a
/// propagated container mount — leaves the superblock alive, and guidance
/// naming only that one point would silently accomplish nothing (#3053
/// review P2). Mounts in other namespaces are invisible from here; this is
/// best-effort by nature.
fn mount_points_for_device_in(content: &str, path: &Path) -> Vec<PathBuf> {
    let mounts = proc_mounts_in(content);
    let Some(device) = mounts
        .iter()
        .filter(|m| path == m.mount_point || path.starts_with(&m.mount_point))
        .max_by_key(|m| m.mount_point.as_os_str().len())
        .map(|m| m.device.clone())
    else {
        return Vec::new();
    };
    let mut all: Vec<PathBuf> = mounts
        .into_iter()
        .filter(|m| m.device == device)
        .map(|m| m.mount_point)
        .collect();
    all.sort();
    all
}

/// Best-effort resolution of ALL mount points of the filesystem containing
/// `fs_root`, for umount-cycle recovery guidance.
///
/// The btrfs-base backend's `fs_root` is `<btrfs_mount>/ws-ckpt-data` — a
/// SUBDIRECTORY of the host partition — so guidance printing "umount
/// <fs_root>" would hand operators a command that fails with "not mounted"
/// at the exact moment the backend is pinned and they are most stressed.
/// Falls back to `fs_root` itself (correct for btrfs-loop, whose fs_root IS
/// the mount point) when /proc/mounts is unreadable or unmatched.
pub async fn mount_points_for(fs_root: &Path) -> Vec<PathBuf> {
    match tokio::fs::read_to_string("/proc/mounts").await {
        Ok(content) => {
            let mounts = mount_points_for_device_in(&content, fs_root);
            if mounts.is_empty() {
                vec![fs_root.to_path_buf()]
            } else {
                mounts
            }
        }
        Err(e) => {
            warn!(
                "cannot resolve mount points for {:?} ({}); recovery guidance falls back to the path itself",
                fs_root, e
            );
            vec![fs_root.to_path_buf()]
        }
    }
}

/// Pure phrasing of the umount-cycle recovery guidance (split out for tests).
/// `mount_points` are ALL mount points of the filesystem containing
/// `fs_root` (see [`mount_points_for_device_in`]):
///
/// * any mount is `/` → a full live umount is impossible; recommend a reboot
///   instead of the rejected (or forced-catastrophic) `umount /` (#3053
///   review P1-a);
/// * several mounts → ALL must go, because the cleaner resets only when the
///   LAST mount of the device disappears (#3053 review P2);
/// * exactly one → the plain umount cycle.
fn recovery_guidance_text(mount_points: &[PathBuf], fs_root: &Path) -> String {
    if mount_points.iter().any(|m| m == Path::new("/")) {
        return format!(
            "reboot the host — the btrfs filesystem containing {:?} is mounted at / (mount \
             points: {:?}) and cannot be fully umounted while the system is running",
            fs_root, mount_points
        );
    }
    if mount_points.len() > 1 {
        return format!(
            "stop ws-ckpt, umount ALL of {:?} (every mount point of the same btrfs filesystem, \
             which contains {:?} — the cleaner only resets when the LAST mount goes away), \
             start ws-ckpt",
            mount_points, fs_root
        );
    }
    let target = mount_points
        .first()
        .map(PathBuf::as_path)
        .unwrap_or(fs_root);
    format!(
        "stop ws-ckpt, umount {:?} (the btrfs filesystem containing {:?}), start ws-ckpt",
        target, fs_root
    )
}

/// Operator-facing recovery guidance for pinned backend space: resolves ALL
/// real mount points of the filesystem containing `fs_root` and phrases the
/// umount cycle — a reboot when the root mount is involved, an umount-all
/// list when the device has several mount points.
pub async fn recovery_guidance(fs_root: &Path) -> String {
    let mount_points = mount_points_for(fs_root).await;
    recovery_guidance_text(&mount_points, fs_root)
}

/// Delete a subvolume, kicking the kernel cleaner synchronously when the
/// backend is nearly full (`risk == High`).
///
/// High-risk path: resolve the subvolume id BEFORE deletion (the path is
/// unresolvable afterwards), delete, commit the transaction to KICK the
/// cleaner, wait for the drop via a bounded `btrfs subvolume sync`, then
/// commit again to publish the freed space. The kick-before-wait ordering is
/// load-bearing: `subvolume sync` only polls (see [`sync_subvolume_deletes`]),
/// so waiting first would burn the entire timeout while a stalled cleaner —
/// exactly the regime this guard exists for — stays asleep (#3053).
///
/// A cleaner that still cannot reclaim (true ENOSPC) keeps the delete's own
/// success semantics — the subvolume IS deleted from the namespace — but
/// logs an explicit WARN with the umount-cycle recovery guidance instead of
/// failing silently, because the space may stay pinned.
pub async fn delete_subvolume_with_risk(
    path: &Path,
    fs_root: &Path,
    risk: SpaceRisk,
) -> Result<()> {
    if risk == SpaceRisk::Low {
        return delete_subvolume(path).await;
    }

    // Best-effort id capture; deletion proceeds even if rootid fails.
    let id = match get_subvolume_id(path).await {
        Ok(id) => Some(id),
        Err(e) => {
            warn!(
                "guarded delete: cannot resolve subvolume id of {} ({:#}); \
                 will not be able to verify cleaner reclaim",
                path.display(),
                e
            );
            None
        }
    };

    delete_subvolume(path).await?;

    let Some(id) = id else {
        // No id → no bounded wait possible, but the KICK does not depend on
        // the id: a commit is what wakes the cleaner. Skipping it here would
        // reproduce exactly the #3053 failure — delete queued, cleaner never
        // woken — while still returning Ok(()) (review P1-b).
        commit_filesystem(fs_root).await;
        warn!(
            "guarded delete: {} deleted under high backend usage but its subvolume id is unknown; \
             kicked the cleaner with a transaction commit but cannot verify reclaim — watch \
             `btrfs subvolume list -d {}` for zombie subvolumes (#3053)",
            path.display(),
            fs_root.display()
        );
        return Ok(());
    };

    // Kick the cleaner BEFORE waiting: a transaction commit is what wakes it,
    // while `btrfs subvolume sync` only polls for the root id to disappear.
    // Waiting first would burn the whole timeout when the cleaner is stalled
    // — exactly the regime this guard exists for (#3053).
    commit_filesystem(fs_root).await;

    let sync_outcome = sync_subvolume_deletes(fs_root, &[id], DELETE_SYNC_TIMEOUT).await;

    // Commit again so extents the cleaner freed stop sitting pinned: this
    // publishes the reclaimed space to get_usage before we classify the
    // outcome — see commit_filesystem.
    commit_filesystem(fs_root).await;

    // Classify on the authoritative dead list rather than on sync's exit
    // status: sync can time out or fail after the cleaner already drained the
    // subvolume, and (pathologically) report success while the id lingers.
    let still_pending = list_deleted_subvolumes(fs_root)
        .await
        .map(|ids| ids.contains(&id))
        .unwrap_or(true);
    if still_pending {
        let sync_note = match &sync_outcome {
            Ok(()) => "sync reported success but the id is still on the dead list".to_string(),
            Err(e) => format!("sync did not complete: {:#}", e),
        };
        warn!(
            "guarded delete: subvolume {} ({}) deleted but the cleaner could not reclaim it \
             within {}s ({}). It is now a DELETED zombie pinning backend space; daemon restarts \
             will NOT free it (mount is reused by design). Manual recovery: {} — the cleaner \
             drains zombies within minutes of a fresh mount cycle (#3053)",
            id,
            path.display(),
            DELETE_SYNC_TIMEOUT.as_secs(),
            sync_note,
            recovery_guidance(fs_root).await
        );
    } else {
        match &sync_outcome {
            Ok(()) => info!(
                "guarded delete: cleaner reclaimed subvolume {} ({}) synchronously",
                id,
                path.display()
            ),
            Err(e) => info!(
                "guarded delete: cleaner reclaimed subvolume {} ({}) after sync reported: {:#}",
                id,
                path.display(),
                e
            ),
        }
    }
    Ok(())
}

/// Convenience wrapper for single-delete callers: assess space risk, then
/// delete with the guard. Batch callers must use [`delete_subvolumes_guarded`]
/// instead — per-item guarding would pay the bounded cleaner wait once per
/// item (#3053 review P1-c).
pub async fn delete_subvolume_space_aware(path: &Path, fs_root: &Path) -> Result<()> {
    let risk = assess_space_risk(fs_root).await;
    delete_subvolume_with_risk(path, fs_root, risk).await
}

/// Unguarded (Low-risk) single delete mapped onto the batch outcome type:
/// a missing path is [`SnapshotDeleteOutcome::NotFound`], a failed delete is
/// `Failed`, success is `Removed`.
pub async fn delete_subvolume_outcome(path: &Path) -> SnapshotDeleteOutcome {
    match path_exists_fallible(path).await {
        Ok(false) => return SnapshotDeleteOutcome::NotFound,
        Ok(true) => {}
        Err(e) => return SnapshotDeleteOutcome::Failed(format!("{:#}", e)),
    }
    match delete_subvolume(path).await {
        Ok(()) => SnapshotDeleteOutcome::Removed,
        Err(e) => SnapshotDeleteOutcome::Failed(format!("{:#}", e)),
    }
}

/// Batch guarded delete for High-risk callers (#3053 review P1-c): per-item
/// rootid capture + delete, then ONE kick commit, ONE multi-id bounded
/// `btrfs subvolume sync`, and ONE visibility commit for the WHOLE batch.
///
/// Why batch: the production cleanup chain hands the backend a batch of
/// snapshots to delete; guarding each item individually would serialize
/// (2 commit timeouts + 1 sync timeout) PER snapshot — ~90s worst case each,
/// i.e. ~30 minutes for a 20-snapshot pass on a stalled cleaner. `btrfs
/// subvolume sync` natively waits on multiple ids, so one bounded wait
/// covers the batch and the worst-case added latency becomes constant in
/// batch size.
///
/// Returns one outcome per input path, aligned by index. A subvolume the
/// cleaner could not drain in time is still `Removed` (it IS deleted from
/// the namespace) — the stall is surfaced as a single summary zombie WARN
/// with recovery guidance, matching the per-item guarded delete's
/// semantics.
///
/// Trade-off vs per-item guarding: at TRUE ENOSPC (100%, not merely past
/// the guard threshold) a later delete in the batch can fail its metadata
/// reservation because earlier drops have not freed space yet — the old
/// per-item sync+commit sequence would have made room first. Such items are
/// reported per-item as `Failed` (never silently), callers roll back their
/// index detaches, and the next cleanup pass retries once the shared wait
/// has freed space. Bounded latency in the common >=95% regime outweighs
/// this edge.
pub async fn delete_subvolumes_guarded(
    paths: &[PathBuf],
    fs_root: &Path,
) -> Vec<SnapshotDeleteOutcome> {
    enum ItemState {
        Done(SnapshotDeleteOutcome),
        /// Deleted with a known id; the shared wait below classifies it.
        Pending,
    }

    let mut states: Vec<ItemState> = Vec::with_capacity(paths.len());
    let mut pending: Vec<u64> = Vec::new();
    let mut deleted_without_id = false;

    // Phase 1: per-item rootid capture (before delete — unresolvable
    // afterwards) + delete. Deleting is metadata-cheap; the expensive part
    // (cleaner drop) is deferred to the single shared wait below.
    for path in paths {
        match path_exists_fallible(path).await {
            Ok(false) => {
                states.push(ItemState::Done(SnapshotDeleteOutcome::NotFound));
                continue;
            }
            Ok(true) => {}
            Err(e) => {
                states.push(ItemState::Done(SnapshotDeleteOutcome::Failed(format!(
                    "{:#}",
                    e
                ))));
                continue;
            }
        }
        let id = match get_subvolume_id(path).await {
            Ok(id) => Some(id),
            Err(e) => {
                warn!(
                    "guarded batch delete: cannot resolve subvolume id of {} ({:#}); \
                     will kick the cleaner but cannot verify its reclaim",
                    path.display(),
                    e
                );
                None
            }
        };
        if let Err(e) = delete_subvolume(path).await {
            states.push(ItemState::Done(SnapshotDeleteOutcome::Failed(format!(
                "{:#}",
                e
            ))));
            continue;
        }
        match id {
            Some(id) => {
                states.push(ItemState::Pending);
                pending.push(id);
            }
            None => {
                deleted_without_id = true;
                states.push(ItemState::Done(SnapshotDeleteOutcome::Removed));
            }
        }
    }

    // Phase 2: ONE kick for the whole batch — and the kick runs even when
    // every rootid capture failed (pending empty): a queued delete must
    // never be left without a woken cleaner, the same rule as the
    // single-delete guarded path (review P1-b). Kick-before-wait:
    // `subvolume sync` only polls; the commit is what wakes the cleaner
    // (see module header, #3053).
    if !pending.is_empty() || deleted_without_id {
        commit_filesystem(fs_root).await;
    }

    if !pending.is_empty() {
        // ONE bounded multi-id wait + ONE visibility commit for the batch.
        let sync_outcome =
            sync_subvolume_deletes(fs_root, &pending, BATCH_DELETE_SYNC_TIMEOUT).await;
        commit_filesystem(fs_root).await;

        // Phase 3: classify per id on the authoritative dead list — sync's
        // exit status is batch-wide, individual ids may have drained even
        // when it timed out. A failed re-check assumes the worst (still
        // pending) so a zombie is never reported as reclaimed.
        let still_dead = match list_deleted_subvolumes(fs_root).await {
            Ok(ids) => ids,
            Err(e) => {
                warn!(
                    "guarded batch delete: cannot re-check the dead list ({:#}); \
                     assuming the batch is still pending",
                    e
                );
                pending.clone()
            }
        };
        let zombies: Vec<u64> = pending
            .iter()
            .copied()
            .filter(|id| still_dead.contains(id))
            .collect();
        if zombies.is_empty() {
            info!(
                "guarded batch delete: cleaner reclaimed all {} subvolume(s) synchronously",
                pending.len()
            );
        } else {
            let sync_note = match &sync_outcome {
                Ok(()) => "sync reported success but ids remain on the dead list".to_string(),
                Err(e) => format!("sync did not complete: {:#}", e),
            };
            warn!(
                "guarded batch delete: {} of {} subvolume(s) {:?} deleted but NOT reclaimed by \
                 the cleaner within {}s ({}). They are DELETED zombies pinning backend space; \
                 daemon restarts will NOT free them (mount is reused by design). Manual \
                 recovery: {} — the cleaner drains zombies within minutes of a fresh mount \
                 cycle (#3053)",
                zombies.len(),
                pending.len(),
                zombies,
                BATCH_DELETE_SYNC_TIMEOUT.as_secs(),
                sync_note,
                recovery_guidance(fs_root).await
            );
        }
    }

    states
        .into_iter()
        .map(|s| match s {
            ItemState::Done(outcome) => outcome,
            ItemState::Pending => SnapshotDeleteOutcome::Removed,
        })
        .collect()
}

async fn delete_subvolumes_space_aware(
    paths: &[PathBuf],
    fs_root: &Path,
) -> Vec<SnapshotDeleteOutcome> {
    if assess_space_risk(fs_root).await == SpaceRisk::High {
        delete_subvolumes_guarded(paths, fs_root).await
    } else {
        let mut outcomes = Vec::with_capacity(paths.len());
        for path in paths {
            outcomes.push(delete_subvolume_outcome(path).await);
        }
        outcomes
    }
}

async fn delete_recovery_batch(paths: &[PathBuf], fs_root: &Path) -> Vec<String> {
    if paths.is_empty() {
        return Vec::new();
    }

    let outcomes = delete_subvolumes_space_aware(paths, fs_root).await;
    let retry: Vec<(PathBuf, String)> = paths
        .iter()
        .zip(outcomes)
        .filter_map(|(path, outcome)| match outcome {
            SnapshotDeleteOutcome::Failed(error) => Some((path.clone(), error)),
            SnapshotDeleteOutcome::Removed | SnapshotDeleteOutcome::NotFound => None,
        })
        .collect();
    if retry.is_empty() {
        return Vec::new();
    }

    for (path, error) in &retry {
        warn!(
            "failed to delete subvolume {:?} during workspace recovery: {}; retrying",
            path, error
        );
    }
    let retry_paths: Vec<PathBuf> = retry.iter().map(|(path, _)| path.clone()).collect();
    retry
        .into_iter()
        .zip(delete_subvolumes_space_aware(&retry_paths, fs_root).await)
        .filter_map(|((path, initial_error), outcome)| match outcome {
            SnapshotDeleteOutcome::Failed(retry_error) => Some(format!(
                "{}: initial error: {}; retry error: {}",
                path.display(),
                initial_error,
                retry_error
            )),
            SnapshotDeleteOutcome::Removed | SnapshotDeleteOutcome::NotFound => None,
        })
        .collect()
}

pub(crate) async fn recovery_snapshot_paths(snapshot_dir: &Path) -> Result<Vec<PathBuf>> {
    let mut entries = match tokio::fs::read_dir(snapshot_dir).await {
        Ok(entries) => entries,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(error) => {
            return Err(error).with_context(|| {
                format!(
                    "failed to open snapshot directory {}",
                    snapshot_dir.display()
                )
            });
        }
    };

    let mut snapshots = Vec::new();
    while let Some(entry) = entries.next_entry().await.with_context(|| {
        format!(
            "failed to scan snapshot directory {}",
            snapshot_dir.display()
        )
    })? {
        let path = entry.path();
        if entry
            .file_type()
            .await
            .with_context(|| format!("failed to inspect snapshot entry {}", path.display()))?
            .is_dir()
        {
            snapshots.push(path);
        }
    }
    Ok(snapshots)
}

pub(super) async fn delete_recovery_subvolumes(
    snapshot_dir: &Path,
    workspace_subvolume: &Path,
    fs_root: &Path,
    original_path: &str,
) -> Result<()> {
    let snapshots = recovery_snapshot_paths(snapshot_dir)
        .await
        .with_context(|| {
            format!(
                "workspace data was restored to {}, but backend teardown could not start; move the \
                 restored directory aside and retry recovery by workspace ID",
                original_path
            )
        })?;

    let snapshot_failures = delete_recovery_batch(&snapshots, fs_root).await;
    if !snapshot_failures.is_empty() {
        bail!(
            "workspace data was restored to {}, but snapshot teardown remains incomplete and the \
             workspace subvolume was preserved: {}; move the restored directory aside and retry \
             recovery by workspace ID",
            original_path,
            snapshot_failures.join("; ")
        );
    }

    let workspace = [workspace_subvolume.to_path_buf()];
    let workspace_failures = delete_recovery_batch(&workspace, fs_root).await;
    if !workspace_failures.is_empty() {
        bail!(
            "workspace data was restored to {}, but backend teardown remains incomplete: {}; \
             move the restored directory aside and retry recovery by workspace ID",
            original_path,
            workspace_failures.join("; ")
        );
    }

    Ok(())
}

/// Shared `cleanup_snapshots` implementation for both btrfs backends:
/// assess backend fullness ONCE, then either batch-guard the whole list
/// (High risk → one kick + one multi-id sync + one commit, #3053 review
/// P1-c) or plain-delete per item (Low risk), reporting one outcome per
/// requested id.
pub async fn cleanup_snapshots_batch(
    snap_dir: &Path,
    fs_root: &Path,
    snapshot_ids: &[String],
) -> Vec<(String, SnapshotDeleteOutcome)> {
    // Refuse ids that are not a single path component BEFORE any path is
    // constructed: the batch contract keeps per-item outcomes, so an unsafe
    // id fails its own entry while valid ids in the same batch still delete.
    let mut slots: Vec<Option<SnapshotDeleteOutcome>> = snapshot_ids.iter().map(|_| None).collect();
    let mut valid: Vec<(usize, PathBuf)> = Vec::new();
    for (index, id) in snapshot_ids.iter().enumerate() {
        match ensure_snapshot_id_is_single_component(id) {
            Ok(()) => valid.push((index, snap_dir.join(id))),
            Err(error) => slots[index] = Some(SnapshotDeleteOutcome::Failed(format!("{error:#}"))),
        }
    }
    if !valid.is_empty() {
        let valid_paths: Vec<PathBuf> = valid.iter().map(|(_, path)| path.clone()).collect();
        let outcomes = delete_subvolumes_space_aware(&valid_paths, fs_root).await;
        for ((index, _), outcome) in valid.into_iter().zip(outcomes) {
            slots[index] = Some(outcome);
        }
    }
    let outcomes = slots
        .into_iter()
        .map(|slot| slot.expect("every slot is filled"));
    snapshot_ids
        .iter()
        .cloned()
        .zip(outcomes)
        .inspect(|(id, outcome)| match outcome {
            SnapshotDeleteOutcome::Removed => info!("cleanup: removed snapshot {}", id),
            SnapshotDeleteOutcome::NotFound => warn!(
                "cleanup: snapshot {} already gone (index/filesystem mismatch)",
                id
            ),
            SnapshotDeleteOutcome::Failed(e) => {
                warn!("cleanup: failed to delete snapshot {}: {}", id, e)
            }
        })
        .collect()
}

/// Bootstrap-time zombie sweep (#3053): detect DELETED subvolumes left by a
/// previous run's cleaner-stalled deletions and kick the cleaner with a
/// transaction commit — the only chance a plain restart gets at waking it,
/// since the daemon reuses the existing mount by design (#2809).
///
/// Never fails. How far the sweep goes is decided by [`ZombieSweepPolicy`]
/// (review P1-a):
///
/// * [`ZombieSweepPolicy::KickThenWait`] (dedicated loop image): every
///   dead-list entry is ws-ckpt's own, so the sweep follows the kick with a
///   bounded `subvolume sync` wait + visibility commit + re-check. Blocks
///   startup at most `wait_timeout` + two commit timeouts.
/// * [`ZombieSweepPolicy::KickOnly`] (shared host partition, possibly `/`):
///   `list -d` is FILESYSTEM-WIDE — entries may be other tools' subvolumes.
///   The sweep still kicks (a commit is fs-global, cheap, and starts the
///   cleaner for everyone's benefit) but does NOT wait: blocking ws-ckpt
///   startup on subvolumes it does not own is not acceptable, and an
///   immediate re-check would race the just-started cleaner anyway. The WARN
///   is explicitly labeled fs-wide, and the periodic health check tracks the
///   count afterwards.
pub async fn sweep_zombie_subvolumes(
    fs_root: &Path,
    policy: ZombieSweepPolicy,
) -> ZombieSweepOutcome {
    let ids = match list_deleted_subvolumes(fs_root).await {
        Ok(ids) if ids.is_empty() => return ZombieSweepOutcome::Clear,
        Ok(ids) => ids,
        Err(e) => {
            warn!(
                "zombie sweep: cannot list deleted subvolumes on {:?}: {:#}",
                fs_root, e
            );
            return ZombieSweepOutcome::Unresolved;
        }
    };

    let ZombieSweepPolicy::KickThenWait { wait_timeout } = policy else {
        warn!(
            "zombie sweep: `subvolume list -d` on {:?} reports {} deleted subvolume(s) {:?} \
             FILESYSTEM-WIDE — this is a SHARED backend, so entries may belong to other tools, \
             not necessarily ws-ckpt. They pin backend space until the kernel cleaner drains \
             them. Kicking the cleaner with a transaction commit; it continues in the \
             background and the periodic health check tracks the count (startup is NOT blocked \
             waiting on subvolumes ws-ckpt does not own). If the count never shrinks, manual \
             recovery: {} (#3053)",
            fs_root,
            ids.len(),
            ids,
            recovery_guidance(fs_root).await
        );
        commit_filesystem(fs_root).await;
        return ZombieSweepOutcome::Unresolved;
    };

    warn!(
        "zombie sweep: {} deleted subvolume(s) {:?} on {:?} are still awaiting cleaner reclaim \
         (they pin backend space); kicking the cleaner with a transaction commit, then waiting \
         via `btrfs subvolume sync` (timeout {}s)",
        ids.len(),
        ids,
        fs_root,
        wait_timeout.as_secs()
    );
    // Kick BEFORE waiting — `subvolume sync` only polls; a commit is what
    // wakes the cleaner (same ordering rationale as delete_subvolume_with_risk,
    // #3053). Without this the wait below races a cleaner that was never
    // started and the post-check almost always cries "STILL not reclaimed"
    // even when draining was seconds away.
    commit_filesystem(fs_root).await;
    if let Err(e) = sync_subvolume_deletes(fs_root, &ids, wait_timeout).await {
        warn!("zombie sweep: subvolume sync did not complete: {:#}", e);
    }
    // Commit the drop so reclaimed space is actually released before the
    // post-check (extents sit pinned until the transaction commits).
    commit_filesystem(fs_root).await;

    match list_deleted_subvolumes(fs_root).await {
        Ok(remaining) if remaining.is_empty() => {
            info!("zombie sweep: cleaner reclaimed all deleted subvolumes; backend space released");
            ZombieSweepOutcome::Clear
        }
        Ok(remaining) => {
            warn!(
                "zombie sweep: {} deleted subvolume(s) {:?} STILL not reclaimed — backend space \
                 stays pinned and restarting the daemon alone will not free it (mount is reused \
                 by design). Manual recovery: {}; the cleaner drains zombies within minutes of a \
                 fresh mount cycle (#3053)",
                remaining.len(),
                remaining,
                recovery_guidance(fs_root).await
            );
            ZombieSweepOutcome::Unresolved
        }
        Err(e) => {
            warn!(
                "zombie sweep: cannot re-check deleted subvolumes on {:?}: {:#}",
                fs_root, e
            );
            ZombieSweepOutcome::Unresolved
        }
    }
}

/// Compute the diff between two btrfs snapshots using `btrfs send --no-data -p`.
///
/// Requires root privileges and a btrfs filesystem.
///
/// Uses `std::process::Command` (blocking) inside `spawn_blocking` to avoid
/// tokio setting the pipe fd to O_NONBLOCK, which causes `btrfs receive --dump`
/// to fail with EAGAIN ("Resource temporarily unavailable").
pub async fn diff_between_snapshots(snap_from: &Path, snap_to: &Path) -> Result<Vec<DiffEntry>> {
    let cancel = DiffCancellation::new();
    let _guard = cancel.guard();
    diff_between_snapshots_with_cancel(snap_from, snap_to, &cancel).await
}

#[derive(Clone)]
struct DiffCancellation {
    cancelled: Arc<std::sync::atomic::AtomicBool>,
    // Both child PIDs are registered. Cancellation takes this lock around
    // waitid(WNOWAIT) + kill, and the coordinator reaps each child with
    // try_wait under the same lock before clearing its slot. A PID is therefore
    // never signaled after it has been reaped and recycled.
    pids: Arc<std::sync::Mutex<DiffPids>>,
}

#[derive(Default)]
struct DiffPids {
    sender: libc::pid_t,
    receiver: libc::pid_t,
}

impl DiffCancellation {
    fn new() -> Self {
        Self {
            cancelled: Arc::new(std::sync::atomic::AtomicBool::new(false)),
            pids: Arc::new(std::sync::Mutex::new(DiffPids::default())),
        }
    }

    /// Register both children while holding the cancellation lock.
    /// Cancellation either observes these unreaped PIDs and kills them, or
    /// has already set the flag; the latter is reported so the caller can
    /// terminate and reap both children without starting normal work.
    fn record_pids(&self, sender: u32, receiver: u32) -> bool {
        let mut pids = self.pids.lock().unwrap_or_else(|err| err.into_inner());
        pids.sender = sender as libc::pid_t;
        pids.receiver = receiver as libc::pid_t;
        !self.is_cancelled()
    }

    /// Reap a child without ever holding the PID lock across a blocking wait.
    /// try_wait runs under the cancellation lock, so cancellation either sees
    /// an unreaped child and kills it, or sees the slot cleared after reap.
    fn reap_child(
        &self,
        sender: bool,
        child: &mut std::process::Child,
    ) -> std::io::Result<std::process::ExitStatus> {
        loop {
            let mut pids = self.pids.lock().unwrap_or_else(|err| err.into_inner());
            if let Some(status) = child.try_wait()? {
                let slot = if sender {
                    &mut pids.sender
                } else {
                    &mut pids.receiver
                };
                *slot = 0;
                return Ok(status);
            }
            drop(pids);
            if self.is_cancelled() {
                self.kill_child(sender);
            }
            std::thread::sleep(std::time::Duration::from_millis(1));
        }
    }

    fn kill_child(&self, sender: bool) {
        let pids = self.pids.lock().unwrap_or_else(|err| err.into_inner());
        kill_unreaped_child(if sender { pids.sender } else { pids.receiver });
    }

    fn terminate(&self, sender: bool, child: &mut std::process::Child) {
        {
            let mut pids = self.pids.lock().unwrap_or_else(|err| err.into_inner());
            let slot = if sender {
                &mut pids.sender
            } else {
                &mut pids.receiver
            };
            kill_unreaped_child(*slot);
            *slot = 0;
        }
        if child.try_wait().ok().flatten().is_none() {
            let _ = child.kill();
        }
        let _ = child.wait();
    }

    fn terminate_both(&self, sender: &mut std::process::Child, receiver: &mut std::process::Child) {
        {
            let mut pids = self.pids.lock().unwrap_or_else(|err| err.into_inner());
            kill_unreaped_child(pids.sender);
            kill_unreaped_child(pids.receiver);
            pids.sender = 0;
            pids.receiver = 0;
        }
        if sender.try_wait().ok().flatten().is_none() {
            let _ = sender.kill();
        }
        if receiver.try_wait().ok().flatten().is_none() {
            let _ = receiver.kill();
        }
        let _ = sender.wait();
        let _ = receiver.wait();
    }

    fn cancel(&self) {
        if self
            .cancelled
            .swap(true, std::sync::atomic::Ordering::SeqCst)
        {
            return;
        }
        let pids = self.pids.lock().unwrap_or_else(|err| err.into_inner());
        kill_unreaped_child(pids.sender);
        kill_unreaped_child(pids.receiver);
    }

    fn is_cancelled(&self) -> bool {
        self.cancelled.load(std::sync::atomic::Ordering::SeqCst)
    }

    fn guard(&self) -> DiffCancellationGuard {
        DiffCancellationGuard(self.clone())
    }
}

/// Send SIGKILL only while holding the PID-registration lock and only to an
/// unreaped child. waitid(WNOWAIT) fails with ECHILD after the child is reaped.
fn kill_unreaped_child(pid: libc::pid_t) {
    if pid <= 0 {
        return;
    }
    loop {
        let mut info: libc::siginfo_t = unsafe { std::mem::zeroed() };
        let rc = unsafe {
            libc::waitid(
                libc::P_PID,
                pid as libc::id_t,
                &mut info,
                libc::WEXITED | libc::WNOHANG | libc::WNOWAIT,
            )
        };
        if rc == 0 {
            break;
        }
        if std::io::Error::last_os_error().kind() != std::io::ErrorKind::Interrupted {
            return;
        }
    }
    unsafe {
        libc::kill(pid, libc::SIGKILL);
    }
}

struct DiffCancellationGuard(DiffCancellation);

impl Drop for DiffCancellationGuard {
    fn drop(&mut self) {
        self.0.cancel();
    }
}

async fn diff_between_snapshots_with_cancel(
    snap_from: &Path,
    snap_to: &Path,
    cancel: &DiffCancellation,
) -> Result<Vec<DiffEntry>> {
    info!(
        "computing diff between {} and {}",
        snap_from.display(),
        snap_to.display()
    );
    if cancel.is_cancelled() {
        bail!("snapshot diff cancelled");
    }
    let snap_from = snap_from.to_path_buf();
    let snap_to = snap_to.to_path_buf();
    let cancel = cancel.clone();
    crate::pending_writes::spawn_blocking(move || {
        diff_between_snapshots_blocking(&snap_from, &snap_to, &cancel)
    })
    .await
    .context("diff task panicked")?
}

/// Name of the daemon-owned directory under the backend data root that
/// holds internal diff temp snapshots: `<data-root>/.diff-tmp/<ws-id>/<random>`.
///
/// Internal temporary snapshots live OUTSIDE `snapshots/` on purpose: no
/// workspace or snapshot recovery scan can then ever index a crash leftover
/// as a phantom "still available" snapshot record, and no sweep can collide
/// with a user-visible name — older daemon versions allowed users to create
/// formal, even pinned, snapshots named `.diff-tmp-*`, so a name prefix
/// proves nothing about ownership.
pub(crate) const DIFF_TMP_DIR_NAME: &str = ".diff-tmp";

// A cancelled live-diff caller releases the workspace mutation lock before its
// cleanup finishes. Keep a second, directory-scoped lease until cleanup is done;
// retries and recovery take the same lease before sweeping or creating entries.
static DIFF_TMP_LEASES: std::sync::LazyLock<
    std::sync::Mutex<HashMap<PathBuf, Arc<tokio::sync::Mutex<()>>>>,
> = std::sync::LazyLock::new(|| std::sync::Mutex::new(HashMap::new()));

/// Removes the map entry when the final guard is released and no waiter holds
/// another Arc. Keeping the path on the guard makes cleanup independent of the
/// workspace's on-disk lifetime.
pub(crate) struct DiffTempLease {
    path: PathBuf,
    guard: Option<tokio::sync::OwnedMutexGuard<()>>,
}

impl Drop for DiffTempLease {
    fn drop(&mut self) {
        drop(self.guard.take());
        let mut leases = DIFF_TMP_LEASES
            .lock()
            .unwrap_or_else(|err| err.into_inner());
        if leases
            .get(&self.path)
            .is_some_and(|lease| Arc::strong_count(lease) == 1)
        {
            leases.remove(&self.path);
        }
    }
}

pub(crate) async fn lock_diff_tmp_dir(tmp_dir: &Path) -> DiffTempLease {
    let lease = {
        let mut leases = DIFF_TMP_LEASES
            .lock()
            .unwrap_or_else(|err| err.into_inner());
        // Also collect entries left by acquisition futures cancelled before
        // they returned a guard.
        leases.retain(|_, lease| Arc::strong_count(lease) > 1);
        leases
            .entry(tmp_dir.to_path_buf())
            .or_insert_with(|| Arc::new(tokio::sync::Mutex::new(())))
            .clone()
    };
    let guard = lease.lock_owned().await;
    DiffTempLease {
        path: tmp_dir.to_path_buf(),
        guard: Some(guard),
    }
}

pub(crate) fn workspace_diff_tmp_dir(backend_root: &Path, ws_id: &str) -> PathBuf {
    backend_root.join(DIFF_TMP_DIR_NAME).join(ws_id)
}

/// Reject snapshot ids that are not a single, safe path component.
///
/// The guarded entry points validate ids with `validate_checkpoint_id_v2`,
/// but the legacy IPC path forwards ids without upstream validation, and
/// `Path::join` normalizes `./` components away, so a string check anywhere
/// above the backend can be bypassed with ids like `./.diff-tmp-backup`.
/// The backend is the one choke point both request families share, so every
/// method that joins a snapshot id into a path validates here — the check is
/// about the shape of the id, never about any reserved prefix.
pub(crate) fn ensure_snapshot_id_is_single_component(snapshot_id: &str) -> Result<()> {
    if snapshot_id.is_empty() {
        bail!("snapshot id must not be empty");
    }
    if snapshot_id == "." || snapshot_id == ".." {
        bail!("snapshot id must not be '.' or '..'");
    }
    if snapshot_id.contains('/') {
        bail!(
            "snapshot id must be a single path component (contains '/'): {:?}",
            snapshot_id
        );
    }
    if snapshot_id.contains('\0') {
        bail!("snapshot id must not contain NUL: {:?}", snapshot_id);
    }
    Ok(())
}

/// Best-effort sweep of one workspace's internal diff temp directory.
///
/// Deletes crash-leftover temp snapshots (each a read-only subvolume pinning
/// backend space exactly like the cleaner-stalled zombies of #3053) with the
/// space-aware delete, so a full backend's kernel cleaner is still driven
/// the same way as for user snapshots. Entries that are not directories —
/// symlinks in particular — are REFUSED and left in place with a warning:
/// the internal directory is daemon-owned, so an unexpected entry type means
/// manual inspection, not silent deletion, and the path check never follows
/// a symlink. Deletion failures warn and keep the entry: the sweep re-runs
/// on that workspace's next diff and on every bootstrap, so a failed cleanup
/// is retried instead of being treated as done.
pub(crate) async fn sweep_diff_tmp_dir(tmp_dir: &Path, fs_root: &Path) -> Vec<String> {
    let _lease = lock_diff_tmp_dir(tmp_dir).await;
    sweep_diff_tmp_dir_locked(tmp_dir, fs_root).await
}

/// Remove a workspace's temp directory after recovery has held its lease for
/// the whole teardown. Uses the locked sweep to avoid waiting on ourselves.
pub(crate) async fn remove_workspace_diff_tmp_dir(tmp_dir: &Path, fs_root: &Path) -> Vec<String> {
    let mut leftovers = sweep_diff_tmp_dir_locked(tmp_dir, fs_root).await;
    match tokio::fs::remove_dir(tmp_dir).await {
        Ok(()) => {}
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
        Err(error) => {
            warn!(
                "failed to remove internal diff temp dir {:?}: {}",
                tmp_dir, error
            );
            leftovers.push(tmp_dir.display().to_string());
        }
    }
    leftovers
}

async fn sweep_diff_tmp_dir_locked(tmp_dir: &Path, fs_root: &Path) -> Vec<String> {
    // Leftover paths the caller must be told about: entries whose
    // space-aware delete failed, non-directory entries the sweep refuses
    // to touch, and the directory itself when it cannot even be scanned.
    // Empty means fully cleaned.
    let mut leftovers: Vec<String> = Vec::new();
    let mut entries = match tokio::fs::read_dir(tmp_dir).await {
        Ok(entries) => entries,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return leftovers,
        Err(error) => {
            warn!(
                "cannot scan internal diff temp directory {}: {:#}",
                tmp_dir.display(),
                error
            );
            leftovers.push(tmp_dir.display().to_string());
            return leftovers;
        }
    };
    loop {
        let entry = match entries.next_entry().await {
            Ok(Some(entry)) => entry,
            Ok(None) => break,
            Err(error) => {
                warn!(
                    "failed to scan internal diff temp directory {}: {:#}",
                    tmp_dir.display(),
                    error
                );
                leftovers.push(tmp_dir.display().to_string());
                return leftovers;
            }
        };
        let path = entry.path();
        // Never follow symlinks: symlink_metadata describes the entry itself,
        // so a link planted inside the daemon-owned directory is refused
        // below instead of resolving to whatever it points at.
        let file_type = match tokio::fs::symlink_metadata(&path).await {
            Ok(metadata) => metadata.file_type(),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => continue,
            Err(error) => {
                warn!(
                    "failed to inspect internal diff temp entry {}: {:#}",
                    path.display(),
                    error
                );
                continue;
            }
        };
        if !file_type.is_dir() {
            warn!(
                "internal diff temp entry {} is not a directory; refusing to clean it, \
                 inspect and remove it manually",
                path.display()
            );
            leftovers.push(path.display().to_string());
            continue;
        }
        match delete_subvolume_space_aware(&path, fs_root).await {
            Ok(()) => info!(
                "removed temp diff snapshot {} left by an interrupted diff",
                path.display()
            ),
            Err(error) => {
                warn!(
                    "failed to remove temp diff snapshot {}: {:#}; will retry on the next \
                     diff or bootstrap",
                    path.display(),
                    error
                );
                leftovers.push(path.display().to_string());
            }
        }
    }

    leftovers
}

/// Bootstrap-time sweep of the whole internal diff temp root.
///
/// Runs inside `bootstrap`, which the daemon awaits before rebuilding
/// workspace watchers or serving any request, so no live diff can exist and
/// every entry under `<data-root>/.diff-tmp/<ws-id>/` is by construction a
/// crash leftover. Each workspace directory is swept and then removed when
/// empty; non-directory entries are refused and warned about, and failures
/// stay for the next bootstrap or that workspace's next diff.
pub(crate) async fn sweep_diff_tmp_root(diff_tmp_root: &Path, fs_root: &Path) {
    let mut workspaces = match tokio::fs::read_dir(diff_tmp_root).await {
        Ok(entries) => entries,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return,
        Err(error) => {
            warn!(
                "cannot scan internal diff temp root {}: {:#}",
                diff_tmp_root.display(),
                error
            );
            return;
        }
    };
    loop {
        let entry = match workspaces.next_entry().await {
            Ok(Some(entry)) => entry,
            Ok(None) => break,
            Err(error) => {
                warn!(
                    "failed to scan internal diff temp root {}: {:#}",
                    diff_tmp_root.display(),
                    error
                );
                return;
            }
        };
        let ws_dir = entry.path();
        let file_type = match tokio::fs::symlink_metadata(&ws_dir).await {
            Ok(metadata) => metadata.file_type(),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => continue,
            Err(error) => {
                warn!(
                    "failed to inspect internal diff temp workspace dir {}: {:#}",
                    ws_dir.display(),
                    error
                );
                continue;
            }
        };
        if !file_type.is_dir() {
            warn!(
                "internal diff temp root entry {} is not a directory; refusing to clean \
                 it, inspect and remove it manually",
                ws_dir.display()
            );
            continue;
        }
        sweep_diff_tmp_dir(&ws_dir, fs_root).await;
        if let Err(error) = tokio::fs::remove_dir(&ws_dir).await {
            warn!(
                "internal diff temp directory {} is not empty after the sweep ({:#}); \
                 leftover entries retry on the next bootstrap or diff",
                ws_dir.display(),
                error
            );
        }
    }
}

/// Warn about legacy-named `.diff-tmp-*` snapshots without touching them.
///
/// Older daemon versions created their diff temp snapshots inside
/// `snapshots/<ws-id>/` and allowed users to create formal — even pinned —
/// snapshots with the same prefix, so neither the name, the presence of an
/// index record, nor the pin state can tell a historical user snapshot from
/// a crash leftover. They are deliberately kept: inspect them and remove
/// unwanted ones with the existing explicit delete command, which updates
/// the index together with the disk state.
pub(crate) async fn warn_legacy_diff_tmp_snapshots(snapshots_root: &Path) {
    let mut workspaces = match tokio::fs::read_dir(snapshots_root).await {
        Ok(entries) => entries,
        Err(_) => return,
    };
    loop {
        let entry = match workspaces.next_entry().await {
            Ok(Some(entry)) => entry,
            Ok(None) => break,
            Err(_) => return,
        };
        let ws_dir = entry.path();
        let mut entries = match tokio::fs::read_dir(&ws_dir).await {
            Ok(entries) => entries,
            Err(_) => continue,
        };
        let mut legacy: Vec<String> = Vec::new();
        loop {
            match entries.next_entry().await {
                Ok(Some(snapshot)) => {
                    if let Ok(name) = snapshot.file_name().into_string() {
                        if name.starts_with(".diff-tmp-") {
                            legacy.push(name);
                        }
                    }
                }
                Ok(None) => break,
                Err(_) => break,
            }
        }
        if !legacy.is_empty() {
            warn!(
                "workspace snapshot directory {} holds legacy-named snapshot(s) [{}]: older \
                 daemon versions allowed users to create formal snapshots with this prefix, so \
                 they are kept untouched; inspect them and delete unwanted ones with the \
                 explicit snapshot delete command so the index stays in sync",
                ws_dir.display(),
                legacy.join(", ")
            );
        }
    }
}

/// Diff a snapshot against the live (writable) workspace subvolume.
///
/// Creates a temporary read-only snapshot of `live_subvol` inside `tmp_dir`
/// (the workspace's daemon-owned directory under `<data-root>/.diff-tmp/`),
/// runs the diff, then removes the temporary snapshot and the now-empty
/// directory regardless of outcome.
///
/// `fs_root` is the backend filesystem root used for space-risk assessment:
/// the temp snapshot is read-only and shares extents (little space to free),
/// but its drop still rides the kernel cleaner — on a full backend an
/// unguarded delete leaves a `list -d` zombie entry that the bootstrap sweep
/// and health check then report (#3053).
pub async fn diff_against_live(
    snap_from: &Path,
    live_subvol: &Path,
    tmp_dir: &Path,
    fs_root: &Path,
) -> Result<Vec<DiffEntry>> {
    let cancel = DiffCancellation::new();
    let _guard = cancel.guard();
    let snap_from = snap_from.to_path_buf();
    let live_subvol = live_subvol.to_path_buf();
    let tmp_dir = tmp_dir.to_path_buf();
    let fs_root = fs_root.to_path_buf();

    // The lease lives in the cleanup task, not the caller's future. If the
    // caller is cancelled, retries and recovery wait here until cleanup ends.
    let lease = lock_diff_tmp_dir(&tmp_dir).await;
    crate::pending_writes::spawn(async move {
        let _lease = lease;
        if cancel.is_cancelled() {
            bail!("snapshot diff cancelled");
        }
        sweep_diff_tmp_dir_locked(&tmp_dir, &fs_root).await;
        if cancel.is_cancelled() {
            bail!("snapshot diff cancelled");
        }
        ensure_create_allowed(&fs_root).await?;
        if cancel.is_cancelled() {
            bail!("snapshot diff cancelled");
        }
        tokio::fs::create_dir_all(&tmp_dir).await.with_context(|| {
            format!(
                "failed to create internal diff temp directory {}",
                tmp_dir.display()
            )
        })?;
        if cancel.is_cancelled() {
            bail!("snapshot diff cancelled");
        }

        use std::hash::{BuildHasher, Hasher, RandomState};
        let h = RandomState::new().build_hasher().finish();
        let tmp_snap = tmp_dir.join(format!("{:06x}", h & 0xFFFFFF));
        if let Err(e) = create_snapshot(&live_subvol, &tmp_snap, true).await {
            let _ = delete_subvolume_space_aware(&tmp_snap, &fs_root).await;
            let _ = tokio::fs::remove_dir(&tmp_dir).await;
            return Err(e)
                .context("failed to create temporary snapshot of live workspace for diff");
        }

        let result = diff_between_snapshots_with_cancel(&snap_from, &tmp_snap, &cancel).await;
        if let Err(e) = delete_subvolume_space_aware(&tmp_snap, &fs_root).await {
            warn!(
                error = %e,
                path = %tmp_snap.display(),
                "failed to remove temp diff snapshot; will retry on the next diff or bootstrap"
            );
        }
        let _ = tokio::fs::remove_dir(&tmp_dir).await;
        result
    })
    .await
    .context("diff cleanup task panicked")?
}

/// Blocking implementation of snapshot diff using `btrfs send | btrfs receive --dump`.
fn diff_between_snapshots_blocking(
    snap_from: &Path,
    snap_to: &Path,
    cancel: &DiffCancellation,
) -> Result<Vec<DiffEntry>> {
    use std::process::{Command as StdCommand, Stdio};

    // The future may have been cancelled while this blocking closure was queued.
    if cancel.is_cancelled() {
        bail!("snapshot diff cancelled");
    }
    let sender = StdCommand::new("btrfs")
        .args(["send", "--no-data", "-p"])
        .arg(snap_from)
        .arg(snap_to)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .context("failed to spawn btrfs send")?;

    let mut receiver = StdCommand::new("btrfs");
    receiver.args(["receive", "--dump"]);
    let parsed = run_btrfs_diff_pipeline(sender, receiver, cancel)?;
    Ok(drop_unchanged_capability_entries(parsed, |path| {
        capability_xattr_unchanged(snap_from, snap_to, path)
    }))
}

/// Parser output plus the paths whose only evidence of change is a
/// `set_xattr` of `security.capability`.
#[derive(Debug)]
struct ParsedDiff {
    entries: Vec<DiffEntry>,
    capability_only: Vec<String>,
}

/// The kernel re-sends `security.capability` for every inode it processes
/// (`finish_inode_if_needed()` calls `send_capabilities()` unconditionally),
/// so an atime update on a file with capabilities produces the same dump
/// lines as a real `setcap`. For such paths compare the xattr in both
/// snapshots and drop the entry when nothing changed.
fn drop_unchanged_capability_entries(
    parsed: ParsedDiff,
    unchanged: impl Fn(&str) -> bool,
) -> Vec<DiffEntry> {
    let ParsedDiff {
        mut entries,
        capability_only,
    } = parsed;
    let drop: HashSet<String> = capability_only
        .into_iter()
        .filter(|path| unchanged(path))
        .collect();
    if !drop.is_empty() {
        entries.retain(|entry| !drop.contains(&entry.path));
    }
    entries
}

/// True only when `security.capability` was read from both snapshots and
/// is identical (including absent in both). Any read error keeps the entry.
fn capability_xattr_unchanged(snap_from: &Path, snap_to: &Path, path: &str) -> bool {
    match (
        read_capability_xattr(&snap_from.join(path)),
        read_capability_xattr(&snap_to.join(path)),
    ) {
        (Ok(before), Ok(after)) => before == after,
        _ => false,
    }
}

/// Read `security.capability` without following symlinks; `Ok(None)` when
/// the attribute is absent.
fn read_capability_xattr(path: &Path) -> std::io::Result<Option<Vec<u8>>> {
    use std::os::unix::ffi::OsStrExt;

    let c_path = std::ffi::CString::new(path.as_os_str().as_bytes())
        .map_err(|_| std::io::Error::from(std::io::ErrorKind::InvalidInput))?;
    let name = c"security.capability";
    let mut buf = vec![0u8; 64];
    loop {
        // SAFETY: both strings are NUL-terminated and `buf` is valid for
        // `buf.len()` bytes for the duration of the call.
        let n = unsafe {
            libc::lgetxattr(
                c_path.as_ptr(),
                name.as_ptr(),
                buf.as_mut_ptr().cast(),
                buf.len(),
            )
        };
        if n >= 0 {
            buf.truncate(n as usize);
            return Ok(Some(buf));
        }
        let err = std::io::Error::last_os_error();
        match err.raw_os_error() {
            Some(libc::ENODATA) => return Ok(None),
            Some(libc::ERANGE) if buf.len() < 64 * 1024 => buf.resize(buf.len() * 4, 0),
            _ => return Err(err),
        }
    }
}

fn run_btrfs_diff_pipeline(
    mut sender: std::process::Child,
    mut receiver: std::process::Command,
    cancel: &DiffCancellation,
) -> Result<ParsedDiff> {
    use std::io::Read;
    use std::process::Stdio;

    let Some(sender_stdout) = sender.stdout.take() else {
        cancel.terminate(true, &mut sender);
        bail!("Failed to capture btrfs send stdout");
    };
    let Some(mut sender_stderr) = sender.stderr.take() else {
        cancel.terminate(true, &mut sender);
        bail!("Failed to capture btrfs send stderr");
    };
    const MAX_SEND_DIAGNOSTIC_BYTES: u64 = 64 * 1024;
    let diagnostic_reader = std::thread::Builder::new().spawn(move || {
        let mut bytes = Vec::new();
        sender_stderr
            .by_ref()
            .take(MAX_SEND_DIAGNOSTIC_BYTES)
            .read_to_end(&mut bytes)?;
        let discarded = std::io::copy(&mut sender_stderr, &mut std::io::sink())?;
        Ok::<_, std::io::Error>((bytes, discarded > 0))
    });
    let diagnostic_reader = match diagnostic_reader {
        Ok(reader) => reader,
        Err(err) => {
            cancel.terminate(true, &mut sender);
            return Err(err).context("failed to start btrfs send diagnostic reader");
        }
    };
    if cancel.is_cancelled() {
        cancel.terminate(true, &mut sender);
        let _ = diagnostic_reader.join();
        bail!("snapshot diff cancelled");
    }
    let mut receiver = match receiver
        .stdin(sender_stdout)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
    {
        Ok(receiver) => receiver,
        Err(err) => {
            cancel.terminate(true, &mut sender);
            let _ = diagnostic_reader.join();
            return Err(err).context("failed to run btrfs receive --dump");
        }
    };
    if !cancel.record_pids(sender.id(), receiver.id()) {
        // Cancellation won the startup window before registration. Own both
        // children immediately instead of relying on receiver EOF.
        cancel.terminate_both(&mut sender, &mut receiver);
        let _ = diagnostic_reader.join();
        bail!("snapshot diff cancelled");
    }

    let Some(mut receiver_stdout) = receiver.stdout.take() else {
        cancel.terminate_both(&mut sender, &mut receiver);
        let _ = diagnostic_reader.join();
        bail!("Failed to capture btrfs receive stdout");
    };
    let Some(mut receiver_stderr) = receiver.stderr.take() else {
        cancel.terminate_both(&mut sender, &mut receiver);
        let _ = diagnostic_reader.join();
        bail!("Failed to capture btrfs receive stderr");
    };
    let stdout_reader = std::thread::Builder::new().spawn(move || {
        let mut bytes = Vec::new();
        receiver_stdout.read_to_end(&mut bytes)?;
        Ok::<_, std::io::Error>(bytes)
    });
    let stdout_reader = match stdout_reader {
        Ok(reader) => reader,
        Err(err) => {
            cancel.terminate_both(&mut sender, &mut receiver);
            let _ = diagnostic_reader.join();
            return Err(err).context("failed to start btrfs receive stdout reader");
        }
    };
    let stderr_reader = std::thread::Builder::new().spawn(move || {
        let mut bytes = Vec::new();
        receiver_stderr.read_to_end(&mut bytes)?;
        Ok::<_, std::io::Error>(bytes)
    });
    let stderr_reader = match stderr_reader {
        Ok(reader) => reader,
        Err(err) => {
            cancel.terminate_both(&mut sender, &mut receiver);
            let _ = stdout_reader.join();
            let _ = diagnostic_reader.join();
            return Err(err).context("failed to start btrfs receive stderr reader");
        }
    };

    let receiver_stdout = match stdout_reader
        .join()
        .map_err(|_| anyhow::anyhow!("btrfs receive stdout reader panicked"))
        .and_then(|bytes| bytes.context("failed to read btrfs receive stdout"))
    {
        Ok(bytes) => bytes,
        Err(err) => {
            cancel.terminate_both(&mut sender, &mut receiver);
            let _ = stderr_reader.join();
            let _ = diagnostic_reader.join();
            return Err(err);
        }
    };
    let receiver_stderr = match stderr_reader
        .join()
        .map_err(|_| anyhow::anyhow!("btrfs receive stderr reader panicked"))
        .and_then(|bytes| bytes.context("failed to read btrfs receive stderr"))
    {
        Ok(bytes) => bytes,
        Err(err) => {
            cancel.terminate_both(&mut sender, &mut receiver);
            let _ = diagnostic_reader.join();
            return Err(err);
        }
    };

    // Reap the receiver under the PID lock. If it closed its pipes but kept
    // running, cancellation can still kill it while this loop waits.
    let receiver_status = match cancel.reap_child(false, &mut receiver) {
        Ok(status) => status,
        Err(err) => {
            cancel.terminate_both(&mut sender, &mut receiver);
            let _ = diagnostic_reader.join();
            return Err(err).context("failed to wait for btrfs receive");
        }
    };
    // A failing receiver may leave the sender blocked on its stdout pipe.
    if !receiver_status.success() {
        cancel.kill_child(true);
    }
    let sender_status = match cancel.reap_child(true, &mut sender) {
        Ok(status) => status,
        Err(err) => {
            cancel.terminate(true, &mut sender);
            let _ = diagnostic_reader.join();
            return Err(err).context("failed to wait for btrfs send");
        }
    };
    let (sender_stderr, truncated) = diagnostic_reader
        .join()
        .map_err(|_| anyhow::anyhow!("btrfs send diagnostic reader panicked"))?
        .context("failed to read btrfs send diagnostics")?;
    if cancel.is_cancelled() {
        bail!("snapshot diff cancelled");
    }
    let sender_stderr = String::from_utf8_lossy(&sender_stderr);
    let sender_message = sender_stderr.trim();
    let truncation_note = if truncated { " [truncated]" } else { "" };
    if !receiver_status.success() {
        let stderr = String::from_utf8_lossy(&receiver_stderr);
        error!("btrfs receive --dump failed: {}", stderr);
        if !sender_message.is_empty() {
            bail!(
                "btrfs receive --dump failed: {}; btrfs send diagnostics: {}{}",
                stderr.trim(),
                sender_message,
                truncation_note
            );
        }
        bail!("btrfs receive --dump failed: {}", stderr.trim());
    }
    if !sender_status.success() {
        error!(
            "btrfs send failed (exit={}): {}",
            sender_status, sender_stderr
        );
        bail!("btrfs send failed: {}{}", sender_message, truncation_note);
    }
    parse_btrfs_diff_bytes_detailed(&receiver_stdout)
}

#[cfg(test)]
fn parse_btrfs_diff_bytes(output: &[u8]) -> Result<Vec<DiffEntry>> {
    parse_btrfs_diff_bytes_detailed(output).map(|parsed| parsed.entries)
}

fn parse_btrfs_diff_bytes_detailed(output: &[u8]) -> Result<ParsedDiff> {
    // btrfs-progs 6.1 escapes paths but emits some ignored metadata as raw bytes.
    // Validate decoded path bytes in dump_path_token, not the entire dump stream.
    let stdout = String::from_utf8_lossy(output);
    parse_btrfs_diff_output_detailed(&stdout)
}

/// Parse `btrfs receive --dump` output into deduplicated DiffEntry items.
///
/// Phase 1 collects: snapshot prefix, temp→real rename map, link pairs,
/// unlinks. A `link new dest=old` paired with `unlink old` encodes an `mv`
/// (btrfs send emits no `rename` line for cross-snapshot mv).
/// Phase 2 emits entries with precedence dedup (Renamed > Added > Deleted > Modified).
#[cfg(test)]
fn parse_btrfs_diff_output(output: &str) -> Result<Vec<DiffEntry>> {
    parse_btrfs_diff_output_detailed(output).map(|parsed| parsed.entries)
}

fn parse_btrfs_diff_output_detailed(output: &str) -> Result<ParsedDiff> {
    let mut snapshot_prefix = String::new();
    let mut rename_map: HashMap<String, String> = HashMap::new();
    let mut link_pairs: Vec<(String, String)> = Vec::new();
    let mut unlinked: HashSet<String> = HashSet::new();
    // Btrfs can move an existing file or non-empty directory to a temporary
    // o<ino>-<gen>-0 name before unlink/rmdir (e.g. overwrite rename `mv A B`
    // or deleting a non-empty directory) or before moving it to its final path.
    // Match the specific rename, since users can also name a path o<ino>-<gen>-0.
    let mut pending_temp_targets: HashMap<String, usize> = HashMap::new();
    let mut staged_renames: HashSet<usize> = HashSet::new();

    for (line_no, line) in output.lines().enumerate() {
        let line = line.trim_start();
        if line.is_empty() {
            continue;
        }
        if let Some(rest) = line.strip_prefix("snapshot") {
            let name = first_token(rest, "snapshot", "path")?;
            if !name.is_empty() {
                snapshot_prefix = format!("{}/", name);
            }
        } else if let Some(rest) = line.strip_prefix("rename") {
            if let Some((src, dst)) = parse_dest_pair(rest, &snapshot_prefix, "rename")? {
                let was_staged = if let Some(rename_line) = pending_temp_targets.remove(&src) {
                    staged_renames.insert(rename_line);
                    true
                } else {
                    false
                };
                if is_btrfs_temp_ref(&dst) {
                    pending_temp_targets.insert(dst.clone(), line_no);
                } else if !was_staged
                    && is_btrfs_temp_ref(&src)
                    && !has_pending_temp_prefix(&src, &pending_temp_targets)
                {
                    rename_map.insert(src, dst);
                }
            }
        } else if let Some(rest) = line.strip_prefix("rmdir") {
            let path = strip_snap_prefix(&first_token(rest, "rmdir", "path")?, &snapshot_prefix);
            if let Some(rename) = pending_temp_targets.remove(&path) {
                staged_renames.insert(rename);
            }
        } else if let Some(rest) = line.strip_prefix("link") {
            if let Some((new_real, dest_path)) = parse_dest_pair(rest, &snapshot_prefix, "link")? {
                link_pairs.push((new_real, dest_path));
            }
        } else if let Some(rest) = line.strip_prefix("unlink") {
            let path = strip_snap_prefix(&first_token(rest, "unlink", "path")?, &snapshot_prefix);
            if let Some(rename) = pending_temp_targets.remove(&path) {
                staged_renames.insert(rename);
            }
            unlinked.insert(path);
        }
    }

    // mv detection: a `link new dest=old` paired with `unlink old` folds into
    // a single Renamed and the matching Deleted is suppressed. Each old path
    // can pair with at most one link — additional links to the same old path
    // fall through to real-hardlink (Added) handling in Phase 2.
    let mut mv_renames: HashMap<String, String> = HashMap::new();
    let mut suppressed_unlinks: HashSet<String> = HashSet::new();
    for (new_real, dest_path) in &link_pairs {
        if unlinked.contains(dest_path) && !suppressed_unlinks.contains(dest_path) {
            mv_renames.insert(new_real.clone(), dest_path.clone());
            suppressed_unlinks.insert(dest_path.clone());
        }
    }

    let mut seen: HashMap<String, usize> = HashMap::new();
    let mut entries: Vec<DiffEntry> = Vec::new();
    // Per path: true while every metadata op seen is a capability set_xattr.
    let mut capability_evidence: HashMap<String, bool> = HashMap::new();
    let mut original_dirs = HashMap::new();

    for (line_no, line) in output.lines().enumerate() {
        let line = line.trim_start();
        if line.is_empty() {
            continue;
        }

        if let Some(rest) = line.strip_prefix("mkfile") {
            let path = resolve_path(rest, &snapshot_prefix, &rename_map, "mkfile")?;
            insert_dedup(&mut seen, &mut entries, path, ChangeType::Added, None);
        } else if let Some(rest) = line.strip_prefix("mkdir") {
            let path = resolve_path(rest, &snapshot_prefix, &rename_map, "mkdir")?;
            insert_dedup(
                &mut seen,
                &mut entries,
                path,
                ChangeType::Added,
                Some("directory".to_string()),
            );
        } else if let Some(rest) = line.strip_prefix("symlink") {
            // First token is the new symlink path (often a temp inode renamed
            // later); `dest=` is the link target string and isn't used.
            let path = resolve_path(rest, &snapshot_prefix, &rename_map, "symlink")?;
            insert_dedup(
                &mut seen,
                &mut entries,
                path,
                ChangeType::Added,
                Some("symlink".to_string()),
            );
        } else if let Some(rest) = line.strip_prefix("link") {
            if let Some((new_real, _)) = parse_dest_pair(rest, &snapshot_prefix, "link")? {
                let resolved_new = resolve_renamed_path(&new_real, &rename_map);
                if let Some(old) = mv_renames.get(&new_real).cloned() {
                    let old = original_dirs
                        .get(&old)
                        .cloned()
                        .or_else(|| original_removal_path(&old, &original_dirs))
                        .unwrap_or_else(|| resolve_renamed_path(&old, &rename_map));
                    insert_dedup(
                        &mut seen,
                        &mut entries,
                        resolved_new.clone(),
                        ChangeType::Renamed,
                        Some(format!("{} → {}", old, resolved_new)),
                    );
                } else {
                    insert_dedup(
                        &mut seen,
                        &mut entries,
                        resolved_new,
                        ChangeType::Added,
                        Some("hardlink".to_string()),
                    );
                }
            }
        } else if let Some(rest) = line.strip_prefix("unlink") {
            let path = strip_snap_prefix(&first_token(rest, "unlink", "path")?, &snapshot_prefix);
            if suppressed_unlinks.contains(&path) {
                original_dirs.remove(&path);
            } else {
                let path = original_dirs
                    .remove(&path)
                    .or_else(|| original_removal_path(&path, &original_dirs))
                    .unwrap_or(path);
                insert_dedup(&mut seen, &mut entries, path, ChangeType::Deleted, None);
            }
        } else if let Some(rest) = line.strip_prefix("rmdir") {
            let path = strip_snap_prefix(&first_token(rest, "rmdir", "path")?, &snapshot_prefix);
            let path = original_dirs
                .remove(&path)
                .or_else(|| original_removal_path(&path, &original_dirs))
                .unwrap_or(path);
            insert_dedup(
                &mut seen,
                &mut entries,
                path,
                ChangeType::Deleted,
                Some("directory".to_string()),
            );
        } else if let Some(rest) = line.strip_prefix("rename") {
            // temp→real renames are folded via rename_map; only emit the rest.
            if let Some((src, dst)) = parse_dest_pair(rest, &snapshot_prefix, "rename")? {
                let original = original_dirs
                    .remove(&src)
                    .or_else(|| original_removal_path(&src, &original_dirs));
                if staged_renames.contains(&line_no) {
                    // Save the full source now, before a parent rmdir drops its mapping.
                    original_dirs.insert(dst, original.unwrap_or(src));
                    continue;
                }
                // A child moved out of a staged tree can itself be named o<ino>-<gen>-0.
                if original.is_some() || !is_btrfs_temp_ref(&src) {
                    let src = original.unwrap_or(src);
                    let dst = resolve_renamed_path(&dst, &rename_map);
                    insert_dedup(
                        &mut seen,
                        &mut entries,
                        dst.clone(),
                        ChangeType::Renamed,
                        Some(format!("{} → {}", src, dst)),
                    );
                }
            }
        } else if let Some(rest) = line.strip_prefix("update_extent") {
            // `btrfs send --no-data` emits update_extent instead of write.
            let path = resolve_path(rest, &snapshot_prefix, &rename_map, "update_extent")?;
            insert_content_change(&mut seen, &mut entries, path);
        } else if let Some(rest) = line.strip_prefix("write") {
            let path = resolve_path(rest, &snapshot_prefix, &rename_map, "write")?;
            insert_content_change(&mut seen, &mut entries, path);
        } else if let Some(rest) = line.strip_prefix("truncate") {
            let path = resolve_path(rest, &snapshot_prefix, &rename_map, "truncate")?;
            insert_content_change(&mut seen, &mut entries, path);
        } else if let Some(rest) = line.strip_prefix("clone") {
            // A reflink (FICLONE, `cp --reflink`) rewrites the destination's data
            // and is sent as `clone` instead of `update_extent`, even with
            // `--no-data`. Only the destination path is parsed: btrfs-progs
            // prints `from=` raw, so it may not be valid UTF-8.
            let path = resolve_path(rest, &snapshot_prefix, &rename_map, "clone")?;
            insert_content_change(&mut seen, &mut entries, path);
        } else if let Some((operation, rest)) = ["mknod", "mkfifo", "mksock"]
            .into_iter()
            .find_map(|op| line.strip_prefix(op).map(|rest| (op, rest)))
        {
            // Special files are created like regular files: a temp inode
            // that a following `rename` moves into place.
            let path = resolve_path(rest, &snapshot_prefix, &rename_map, operation)?;
            insert_dedup(
                &mut seen,
                &mut entries,
                path,
                ChangeType::Added,
                Some("special file".to_string()),
            );
        } else if let Some((operation, rest)) = ["chmod", "chown", "set_xattr", "remove_xattr"]
            .into_iter()
            .find_map(|op| line.strip_prefix(op).map(|rest| (op, rest)))
        {
            // Mode, ownership and xattr changes (setuid bits, file
            // capabilities, ACLs) are undone by a rollback just like content
            // changes, so they must show up in diff and rollback preview and
            // feed the guarded rollback digest. For newly created paths the
            // same commands follow `mkfile`/`mkdir`; the Added entry wins in
            // `insert_dedup`. Only the path is parsed: xattr names and values
            // may be raw bytes.
            let path = resolve_path(rest, &snapshot_prefix, &rename_map, operation)?;
            let is_capability = operation == "set_xattr"
                && dump_path_token(rest, operation, "path")?
                    .1
                    .trim_start()
                    .starts_with("name=security.capability ");
            capability_evidence
                .entry(path.clone())
                .and_modify(|only| *only &= is_capability)
                .or_insert(is_capability);
            insert_dedup(
                &mut seen,
                &mut entries,
                path,
                ChangeType::Modified,
                Some("metadata".to_string()),
            );
        }
        // Skip `utimes`: btrfs send emits it for every touched inode and its
        // parent directories, so it carries no change of its own.
    }

    // Only entries still labelled metadata-only can be capability re-sends;
    // content changes and new paths have their own evidence.
    let capability_only = entries
        .iter()
        .filter(|entry| {
            entry.change_type == ChangeType::Modified
                && entry.detail.as_deref() == Some("metadata")
                && capability_evidence.get(&entry.path) == Some(&true)
        })
        .map(|entry| entry.path.clone())
        .collect();

    Ok(ParsedDiff {
        entries,
        capability_only,
    })
}

fn has_pending_temp_prefix(path: &str, pending_temp_targets: &HashMap<String, usize>) -> bool {
    let mut split_idx = path.len();
    while let Some(slash) = path[..split_idx].rfind('/') {
        if pending_temp_targets.contains_key(&path[..slash]) {
            return true;
        }
        split_idx = slash;
    }
    false
}

fn original_removal_path(path: &str, original_dirs: &HashMap<String, String>) -> Option<String> {
    let mut split_idx = path.len();
    while let Some(slash) = path[..split_idx].rfind('/') {
        if let Some(original) = original_dirs.get(&path[..slash]) {
            return Some(format!("{original}{}", &path[slash..]));
        }
        split_idx = slash;
    }
    None
}

fn resolve_renamed_path(path: &str, rename_map: &HashMap<String, String>) -> String {
    let mut current = path.to_string();
    for _ in 0..64 {
        if let Some(mapped) = rename_map.get(&current) {
            if mapped == &current {
                break;
            }
            current = mapped.clone();
            continue;
        }
        let mut replaced = None;
        let mut split_idx = current.len();
        while let Some(slash) = current[..split_idx].rfind('/') {
            let prefix = &current[..slash];
            if let Some(mapped_prefix) = rename_map.get(prefix) {
                replaced = Some(format!("{mapped_prefix}{}", &current[slash..]));
                break;
            }
            split_idx = slash;
        }
        match replaced {
            Some(next) if next != current => current = next,
            _ => break,
        }
    }
    current
}

/// Record a content change. btrfs send emits xattr items before extent
/// items of the same inode, so a `set_xattr` may already have labelled the
/// path `metadata`; the content change supersedes that label.
fn insert_content_change(
    seen: &mut HashMap<String, usize>,
    entries: &mut Vec<DiffEntry>,
    path: String,
) {
    if let Some(&idx) = seen.get(&path) {
        if entries[idx].change_type == ChangeType::Modified
            && entries[idx].detail.as_deref() == Some("metadata")
        {
            entries[idx].detail = None;
        }
    }
    insert_dedup(seen, entries, path, ChangeType::Modified, None);
}

/// Strip the snapshot prefix from the first token of `rest`, then resolve
/// through `rename_map` (temp → real) when applicable.
fn resolve_path(
    rest: &str,
    snapshot_prefix: &str,
    rename_map: &HashMap<String, String>,
    operation: &'static str,
) -> Result<String> {
    let path = strip_snap_prefix(&first_token(rest, operation, "path")?, snapshot_prefix);
    Ok(resolve_renamed_path(&path, rename_map))
}

/// Parse a `<src>  dest=<dst>` line tail into `(src, dst)`, both with the
/// snapshot prefix stripped. `dest=` for `link`/mvs may carry a bare relative
/// path (no prefix), which `strip_snap_prefix` no-ops cleanly.
fn parse_dest_pair(
    rest: &str,
    snapshot_prefix: &str,
    operation: &'static str,
) -> Result<Option<(String, String)>> {
    let (src, attributes) = dump_path_token(rest, operation, "source")?;
    let Some(destination) = attributes.trim_start().strip_prefix("dest=") else {
        return Ok(None);
    };
    let src = strip_snap_prefix(&src, snapshot_prefix);
    let dst = strip_snap_prefix(
        &first_token(destination, operation, "destination")?,
        snapshot_prefix,
    );
    Ok(Some((src, dst)))
}

/// Insert a DiffEntry, dedup'd by path. Higher-precedence change_type wins
/// on conflict (see `change_precedence`).
fn insert_dedup(
    seen: &mut HashMap<String, usize>,
    entries: &mut Vec<DiffEntry>,
    path: String,
    change_type: ChangeType,
    detail: Option<String>,
) {
    if path.is_empty() {
        return;
    }
    if let Some(&idx) = seen.get(&path) {
        if change_precedence(&change_type) > change_precedence(&entries[idx].change_type) {
            // Replace both fields together: keeping the old `detail` (e.g.
            // `"directory"` from a prior `rmdir`) when a `mkfile` reuses the
            // path leaks misleading metadata into the new entry.
            entries[idx].change_type = change_type;
            entries[idx].detail = detail;
        }
    } else {
        seen.insert(path.clone(), entries.len());
        entries.push(DiffEntry {
            path,
            change_type,
            detail,
        });
    }
}

/// Renamed > Added > Deleted > Modified.
fn change_precedence(c: &ChangeType) -> u8 {
    match c {
        ChangeType::Renamed => 4,
        ChangeType::Added => 3,
        ChangeType::Deleted => 2,
        ChangeType::Modified => 1,
    }
}

/// Decode the first path using btrfs-progs' dump escaping.
fn first_token(s: &str, operation: &'static str, field: &'static str) -> Result<String> {
    dump_path_token(s, operation, field).map(|(path, _)| path)
}

fn dump_path_token<'a>(
    s: &'a str,
    operation: &'static str,
    field: &'static str,
) -> Result<(String, &'a str)> {
    let s = s.trim_start();
    let bytes = s.as_bytes();
    let mut decoded = Vec::new();
    let mut index = 0;
    while index < bytes.len() && !bytes[index].is_ascii_whitespace() {
        if bytes[index] != b'\\' || index + 1 == bytes.len() {
            decoded.push(bytes[index]);
            index += 1;
            continue;
        }
        let escaped = bytes[index + 1];
        let value = match escaped {
            b'a' => Some(7),
            b'b' => Some(8),
            b'e' => Some(27),
            b'f' => Some(12),
            b'n' => Some(b'\n'),
            b'r' => Some(b'\r'),
            b't' => Some(b'\t'),
            b'v' => Some(11),
            b' ' | b'\\' => Some(escaped),
            _ => None,
        };
        if let Some(value) = value {
            decoded.push(value);
            index += 2;
        } else if index + 3 < bytes.len()
            && bytes[index + 1..index + 4]
                .iter()
                .all(|byte| (b'0'..=b'7').contains(byte))
            && escaped <= b'3'
        {
            let value = (bytes[index + 1] - b'0') * 64
                + (bytes[index + 2] - b'0') * 8
                + (bytes[index + 3] - b'0');
            decoded.push(value);
            index += 4;
        } else {
            decoded.push(b'\\');
            index += 1;
        }
    }
    // Decode after unescaping so octal-encoded UTF-8 bytes form one path.
    // Replacement characters would merge distinct byte names during dedup.
    let path = String::from_utf8(decoded).map_err(|_| DiffError::UnsupportedWorkspacePath {
        operation,
        field,
        token: s[..index].to_string(),
    })?;
    Ok((path, &s[index..]))
}

/// Strip the snapshot name prefix (e.g. `./msg1-step1/`) from a path.
fn strip_snap_prefix(path: &str, prefix: &str) -> String {
    if prefix.is_empty() {
        return path.to_string();
    }
    path.strip_prefix(prefix).unwrap_or(path).to_string()
}

/// Check whether a path's filename is a btrfs internal temporary inode
/// reference (e.g. `o261-118-0` from the `btrfs send` stream).
fn is_btrfs_temp_ref(path: &str) -> bool {
    let name = path.rsplit('/').next().unwrap_or(path);
    if !name.starts_with('o') || name.len() < 4 {
        return false;
    }
    let rest = &name[1..];
    let parts: Vec<&str> = rest.splitn(3, '-').collect();
    parts.len() == 3
        && parts
            .iter()
            .all(|p| !p.is_empty() && p.chars().all(|c| c.is_ascii_digit()))
}

/// Get filesystem usage for the given btrfs mount path.
///
/// Returns (total_bytes, used_bytes). Requires root privileges and a btrfs filesystem.
pub async fn get_filesystem_usage(mount_path: &Path) -> Result<(u64, u64)> {
    let usage = get_filesystem_usage_details(mount_path).await?;
    Ok((usage.total, usage.used))
}

async fn get_filesystem_usage_details(mount_path: &Path) -> Result<FilesystemUsage> {
    let mut command = Command::new("btrfs");
    let output = run_filesystem_usage_command(&mut command, mount_path).await?;

    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        bail!("btrfs filesystem usage failed: {}", stderr.trim());
    }

    parse_filesystem_usage_details(&String::from_utf8_lossy(&output.stdout))
}

async fn run_filesystem_usage_command(
    command: &mut Command,
    mount_path: &Path,
) -> Result<std::process::Output> {
    run_read_only_btrfs_command(command, &["filesystem", "usage", "-b"], mount_path)
        .await
        .context("failed to execute btrfs filesystem usage")
}

async fn run_read_only_btrfs_command(
    command: &mut Command,
    args: &[&str],
    fs_root: &Path,
) -> std::io::Result<std::process::Output> {
    async fn read_pipe<R: AsyncRead + Unpin>(pipe: &mut Option<R>) -> std::io::Result<Vec<u8>> {
        let mut bytes = Vec::new();
        if let Some(pipe) = pipe {
            pipe.read_to_end(&mut bytes).await?;
        }
        Ok(bytes)
    }

    // Bound optional health children through reaping, including kernel waits.
    // Workspace mutations must never queue behind that health-only capacity.
    let probe_slot = crate::health_probe::acquire_slot().await;
    // Both parsers rely on English btrfs-progs field names.
    let mut child = command
        .env("LC_ALL", "C")
        .env("LANG", "C")
        .args(args)
        .arg(fs_root)
        .kill_on_drop(true)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()?;
    let (keep_alive, cancelled) = tokio::sync::oneshot::channel::<()>();
    // Keep ownership through caller cancellation: kill_on_drop alone leaves
    // reaping to Tokio's best-effort orphan queue instead of an awaited wait.
    let owner = tokio::spawn(async move {
        let _probe_slot = probe_slot;
        let mut stdout_pipe = child.stdout.take();
        let mut stderr_pipe = child.stderr.take();
        let output = tokio::select! {
            output = async {
                let (status, stdout, stderr) = tokio::try_join!(
                    child.wait(),
                    read_pipe(&mut stdout_pipe),
                    read_pipe(&mut stderr_pipe),
                )?;
                Ok(std::process::Output { status, stdout, stderr })
            } => output,
            _ = cancelled => Err(std::io::Error::new(
                std::io::ErrorKind::Interrupted,
                "read-only btrfs probe cancelled",
            )),
        };
        drop(stdout_pipe);
        drop(stderr_pipe);
        if output.is_err() {
            let kill_error = child.start_kill().err();
            // A killed child may remain in uninterruptible kernel sleep. Keep the
            // health admission slot until it is reaped to avoid accumulating probes;
            // refreshes and diagnostics can time out while the slot is occupied.
            // Business queries bypass this admission slot.
            child.wait().await.map_err(|error| {
                warn!(%error, ?kill_error, "Failed to reap read-only Btrfs probe");
                std::io::Error::other(format!("failed to reap read-only btrfs probe: {error}"))
            })?;
        }
        output
    });
    let output = owner.await.map_err(|error| {
        std::io::Error::other(format!("read-only btrfs probe task failed: {error}"))
    })?;
    drop(keep_alive);
    output
}

/// Parse btrfs filesystem usage -b output to extract total and used bytes.
///
/// The public tuple retains nominal `Free (estimated)` behavior for health
/// reporting. Deletion risk separately uses its optional minimum and metadata
/// profile usage from [`parse_filesystem_usage_details`].
#[cfg(test)]
fn parse_filesystem_usage(output: &str) -> Result<(u64, u64)> {
    let usage = parse_filesystem_usage_details(output)?;
    Ok((usage.total, usage.used))
}

fn parse_filesystem_usage_details(output: &str) -> Result<FilesystemUsage> {
    let mut total: Option<u64> = None;
    let mut used: Option<u64> = None;
    let mut free_estimated: Option<u64> = None;
    let mut free_estimated_min: Option<u64> = None;
    let mut metadata_profiles = Vec::new();
    let mut malformed_usage = false;
    let mut malformed_metadata_profile = false;

    for line in output.lines() {
        let line = line.trim();
        // Metadata and mixed profiles can exhaust independently of overall
        // data space, preventing the metadata reservation needed for delete.
        if line.starts_with("Metadata,") || line.starts_with("Data+Metadata,") {
            match parse_profile_usage(line) {
                Some((size, profile_used)) if size > 0 => {
                    metadata_profiles.push((size, profile_used));
                }
                _ => malformed_metadata_profile = true,
            }
        } else if line.starts_with("Device size") {
            // Handle both "Device size:" and "Device size (approx):"
            // variants across different btrfs-progs versions.
            if let Some(val) = extract_last_numeric(line) {
                total = Some(val);
            }
        } else if line.starts_with("Used:") || line.starts_with("Used (approx):") {
            if let Some(val) = extract_last_numeric(line) {
                used = Some(val);
            }
        } else if line.starts_with("Free (estimated):") {
            free_estimated = extract_numeric_after_marker(line, "Free (estimated):");
            free_estimated_min = extract_numeric_after_marker(line, "(min:");
            if free_estimated.is_none() || (line.contains("(min:") && free_estimated_min.is_none())
            {
                malformed_usage = true;
            }
        }
    }

    let (total, used) = match (total, free_estimated, used) {
        (Some(t), Some(f), _) => (t, t.saturating_sub(f)),
        (Some(t), None, Some(u)) => (t, u),
        (None, _, _) => {
            warn!("parse_filesystem_usage: 'Device size' field not found in btrfs output");
            malformed_usage = true;
            (0, used.unwrap_or(0))
        }
        (Some(t), None, None) => {
            warn!("parse_filesystem_usage: neither 'Free (estimated)' nor 'Used' field found in btrfs output");
            malformed_usage = true;
            (t, 0)
        }
    };
    let deletion_used = free_estimated_min
        .map(|free| total.saturating_sub(free))
        .unwrap_or(used)
        .max(used);

    Ok(FilesystemUsage {
        total,
        used,
        deletion_used,
        metadata_profiles,
        malformed_usage,
        malformed_metadata_profile,
    })
}

fn parse_profile_usage(line: &str) -> Option<(u64, u64)> {
    Some((
        extract_numeric_after_marker(line, "Size:")?,
        extract_numeric_after_marker(line, "Used:")?,
    ))
}

fn extract_numeric_after_marker(line: &str, marker: &str) -> Option<u64> {
    let token = line.split_once(marker)?.1.split_whitespace().next()?;
    let numeric = token.trim_end_matches(|c: char| !c.is_ascii_digit());
    if numeric.is_empty() || !numeric.chars().all(|c| c.is_ascii_digit()) {
        return None;
    }
    numeric.parse().ok()
}

/// Extract the last numeric value from a line, stripping any non-numeric suffix.
fn extract_last_numeric(line: &str) -> Option<u64> {
    line.split_whitespace().last().and_then(|val| {
        val.trim_end_matches(|c: char| !c.is_ascii_digit())
            .parse()
            .ok()
    })
}

/// Check whether the given path resides on a btrfs filesystem.
pub async fn is_on_btrfs(path: &Path) -> bool {
    let output = Command::new("stat")
        .args(["-f", "-c", "%T"])
        .arg(path)
        .output()
        .await;
    match output {
        Ok(o) if o.status.success() => {
            let fs_type = String::from_utf8_lossy(&o.stdout).trim().to_string();
            fs_type == "btrfs"
        }
        _ => false,
    }
}

/// Information about a mounted btrfs partition.
#[derive(Debug, Clone)]
pub struct MountInfo {
    pub device: String,
    pub mount_point: String,
}

/// Find the first writable physical btrfs mount that passes live validation.
/// Reads `/proc/mounts` once; invalid candidates do not prevent later selection.
/// Returns an error only when no eligible candidate passes validation.
pub async fn find_available_btrfs_partition() -> Result<MountInfo> {
    let content = tokio::fs::read_to_string("/proc/mounts")
        .await
        .context("Failed to read /proc/mounts")?;
    select_valid_btrfs_mount_in(&content, |path| async move {
        validate_btrfs_mount_path(&path).await?;
        validate_live_btrfs_mount(&path).await
    })
    .await
}

async fn select_valid_btrfs_mount_in<F, Fut>(content: &str, mut validate: F) -> Result<MountInfo>
where
    F: FnMut(PathBuf) -> Fut,
    Fut: std::future::Future<Output = Result<()>>,
{
    let candidates = writable_btrfs_mounts_in(content);
    for chosen in &candidates {
        if let Err(error) = validate(PathBuf::from(&chosen.mount_point)).await {
            warn!(mount_point = %chosen.mount_point, error = %error,
                "Skipping unavailable automatically detected btrfs mount");
            continue;
        }
        if candidates.len() > 1 {
            warn!(
                candidates = ?candidates,
                chosen_device = %chosen.device,
                chosen_mount_point = %chosen.mount_point,
                "Multiple writable btrfs mounts found; selecting the first validated candidate. \
                 Pin [backend.btrfs-base] btrfs_mount to make first-install selection explicit."
            );
        }
        return Ok(chosen.clone());
    }
    bail!("No writable physical btrfs partition passed validation")
}

fn writable_btrfs_mounts_in(content: &str) -> Vec<MountInfo> {
    proc_mounts_in(content)
        .into_iter()
        .filter(|entry| entry.is_writable_physical_btrfs())
        .map(|entry| MountInfo {
            device: entry.device,
            mount_point: entry.mount_point.to_string_lossy().into_owned(),
        })
        .collect()
}

/// Validate a selected BtrfsBase mount without searching for a replacement.
pub(crate) async fn validate_btrfs_mount(mount_point: &Path) -> Result<MountInfo> {
    validate_btrfs_mount_path(mount_point).await?;
    let content = tokio::fs::read_to_string("/proc/mounts")
        .await
        .context("Failed to read /proc/mounts while validating BtrfsBase")?;
    let selected = validate_btrfs_mount_in(&content, mount_point)?;
    validate_live_btrfs_mount(mount_point).await?;
    Ok(selected)
}

async fn validate_btrfs_mount_path(mount_point: &Path) -> Result<()> {
    if !mount_point.is_absolute() {
        bail!("BtrfsBase mount point {:?} must be absolute", mount_point);
    }
    let metadata = tokio::fs::metadata(mount_point).await.with_context(|| {
        format!(
            "BtrfsBase mount point {:?} does not exist or cannot be accessed",
            mount_point
        )
    })?;
    if !metadata.is_dir() {
        bail!("BtrfsBase mount point {:?} is not a directory", mount_point);
    }
    Ok(())
}

async fn validate_live_btrfs_mount(mount_point: &Path) -> Result<()> {
    if !is_on_btrfs(mount_point).await {
        bail!(
            "BtrfsBase mount point {:?} is not btrfs in the live filesystem",
            mount_point
        );
    }
    let stat = nix::sys::statvfs::statvfs(mount_point)
        .with_context(|| format!("Failed to inspect live mount flags for {:?}", mount_point))?;
    if stat.flags().contains(nix::sys::statvfs::FsFlags::ST_RDONLY) {
        bail!(
            "BtrfsBase mount point {:?} is read-only in the live filesystem",
            mount_point
        );
    }
    Ok(())
}

fn validate_btrfs_mount_in(content: &str, mount_point: &Path) -> Result<MountInfo> {
    let target = mount_point.components().collect::<PathBuf>();
    if let Some(entry) = proc_mounts_in(content)
        .into_iter()
        .find(|entry| entry.mount_point == target)
    {
        if entry.fs_type != "btrfs" {
            bail!(
                "BtrfsBase mount point {:?} is not btrfs (mounted as {})",
                mount_point,
                entry.fs_type
            );
        }
        if !entry.read_write {
            bail!(
                "BtrfsBase mount point {:?} is read-only or not mounted read-write",
                mount_point
            );
        }
        return Ok(MountInfo {
            device: entry.device,
            mount_point: entry.mount_point.to_string_lossy().into_owned(),
        });
    }
    bail!(
        "BtrfsBase mount point {:?} is not mounted (no exact /proc/mounts entry)",
        mount_point
    )
}

/// Warmup snapshot metadata cache to speed up subsequent btrfs operations.
///
/// Traverses the snapshot directory to trigger the kernel to load btrfs metadata
/// into page cache, significantly reducing cold-start latency for rollback
/// (up to 60-70% improvement for large file scenarios).
/// This is a read-only operation; failure does not affect the main flow.
pub async fn warmup_snapshot_metadata(snap_path: &Path) {
    use tokio::process::Command as TokioCommand;
    info!(
        "warming up snapshot metadata cache for: {}",
        snap_path.display()
    );
    let _ = TokioCommand::new("find")
        .arg(snap_path)
        .arg("-type")
        .arg("f")
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .status()
        .await;
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    #[tokio::test]
    async fn diff_tmp_lease_map_does_not_grow_across_workspace_cycles() {
        let prefix = format!("/tmp/diff-lease-cycle-regression-{}-", std::process::id());
        for cycle in 0..128 {
            let path = PathBuf::from(format!("{prefix}{cycle}"));
            let lease = lock_diff_tmp_dir(&path).await;
            drop(lease);
        }
        assert!(
            !DIFF_TMP_LEASES
                .lock()
                .unwrap_or_else(|err| err.into_inner())
                .keys()
                .any(|path| path.to_string_lossy().starts_with(&prefix)),
            "released workspace leases must not remain in the global map"
        );
    }

    #[test]
    fn cancellation_before_sender_registration_skips_receiver_and_reaps_sender() {
        use std::process::{Command, Stdio};

        let sender = Command::new("/bin/sleep")
            .arg("30")
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .expect("start fake sender");
        let pid = sender.id();
        let dir = tempfile::tempdir().expect("create temporary directory");
        let marker = dir.path().join("receiver-started");
        let mut receiver: std::process::Command = Command::new("/bin/sh");
        receiver
            .arg("-c")
            .arg("echo started > \"$1\"")
            .arg("sh")
            .arg(&marker);

        // Model cancellation in the window after spawn() but before the PID
        // registration: the receiver must never start and the sender must die.
        let cancel = DiffCancellation::new();
        cancel.cancel();
        let error = run_btrfs_diff_pipeline(sender, receiver, &cancel)
            .expect_err("cancellation must win startup");
        assert!(error.to_string().contains("cancelled"), "{error:#}");
        assert!(!marker.exists(), "receiver started after cancellation");
        assert!(
            !Path::new("/proc").join(pid.to_string()).exists(),
            "sender must be reaped before returning"
        );
    }

    #[test]
    fn terminate_both_clears_pid_slots_before_reaping_children() {
        use std::process::{Command, Stdio};

        let mut sender = Command::new("/bin/sleep")
            .arg("30")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("start fake sender");
        let mut receiver = Command::new("/bin/sleep")
            .arg("30")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("start fake receiver");
        let sender_pid = sender.id();
        let receiver_pid = receiver.id();

        let cancel = DiffCancellation::new();
        assert!(cancel.record_pids(sender_pid, receiver_pid));

        cancel.terminate_both(&mut sender, &mut receiver);
        {
            let pids = cancel.pids.lock().unwrap_or_else(|err| err.into_inner());
            assert_eq!(
                pids.sender, 0,
                "sender PID slot must be cleared before reap"
            );
            assert_eq!(
                pids.receiver, 0,
                "receiver PID slot must be cleared before reap"
            );
        }
        assert!(
            !Path::new("/proc").join(sender_pid.to_string()).exists(),
            "sender must be reaped"
        );
        assert!(
            !Path::new("/proc").join(receiver_pid.to_string()).exists(),
            "receiver must be reaped"
        );

        // A subsequent cancellation must not signal an unrelated child process.
        let mut unrelated = Command::new("/bin/sleep")
            .arg("30")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("start unrelated child");
        cancel.cancel();
        assert!(
            unrelated
                .try_wait()
                .expect("poll unrelated child")
                .is_none(),
            "unrelated child must remain alive after cancel()"
        );
        let _ = unrelated.kill();
        let _ = unrelated.wait();
    }

    #[tokio::test]
    async fn cancellation_while_diff_is_queued_does_not_spawn_children() {
        let cancel = DiffCancellation::new();
        let (started_tx, started_rx) = std::sync::mpsc::channel();
        let (release_tx, release_rx) = std::sync::mpsc::channel();
        let blocker = tokio::task::spawn_blocking(move || {
            started_tx.send(()).expect("signal blocker start");
            release_rx.recv().expect("release blocker");
        });
        started_rx.recv().expect("wait for blocker start");

        let queued_cancel = cancel.clone();
        let queued = tokio::spawn(async move {
            diff_between_snapshots_with_cancel(Path::new("from"), Path::new("to"), &queued_cancel)
                .await
        });
        tokio::task::yield_now().await;
        cancel.cancel();
        release_tx.send(()).expect("release blocker");
        blocker.await.expect("blocker must finish");
        let error = queued
            .await
            .expect("diff task must finish")
            .expect_err("queued cancellation must be observed");
        assert!(error.to_string().contains("cancelled"), "{error:#}");
    }

    #[test]
    fn diff_pipeline_reaps_sender_when_receiver_cannot_start() {
        use std::process::{Command, Stdio};

        let mut command = Command::new("/bin/sleep");
        let sender = command
            .arg("20")
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .expect("start fake sender");
        let pid = sender.id();
        let dir = tempfile::tempdir().expect("create temporary directory");
        let receiver = Command::new(dir.path().join("missing-receiver"));
        let error = run_btrfs_diff_pipeline(sender, receiver, &DiffCancellation::new())
            .expect_err("receiver spawn must fail");
        assert!(error.to_string().contains("failed to run btrfs receive"));
        assert!(
            !Path::new("/proc").join(pid.to_string()).exists(),
            "sender must be reaped before returning"
        );
    }

    #[tokio::test]
    async fn auto_selection_skips_live_invalid_candidates_and_stops_at_first_valid() {
        let mounts =
            "/dev/a /first btrfs rw 0 0\n/dev/b /second btrfs rw 0 0\n/dev/c /third btrfs rw 0 0\n";
        let mut attempted = Vec::new();
        let chosen = select_valid_btrfs_mount_in(mounts, |path| {
            attempted.push(path.clone());
            std::future::ready(if path == Path::new("/first") {
                Err(anyhow::anyhow!("mount disappeared after the table read"))
            } else {
                Ok(())
            })
        })
        .await
        .unwrap();
        assert_eq!(chosen.mount_point, "/second");
        assert_eq!(
            attempted,
            [PathBuf::from("/first"), PathBuf::from("/second")]
        );
    }

    #[tokio::test]
    async fn auto_selection_exhausts_invalid_candidates_before_reporting_no_mount() {
        let mounts = "/dev/a /first btrfs rw 0 0\n/dev/b /second btrfs rw 0 0\n";
        let mut attempted = Vec::new();
        let result = select_valid_btrfs_mount_in(mounts, |path| {
            attempted.push(path);
            std::future::ready(Err(anyhow::anyhow!("not live btrfs")))
        })
        .await;
        assert!(result
            .unwrap_err()
            .to_string()
            .contains("No writable physical btrfs"));
        assert_eq!(
            attempted,
            [PathBuf::from("/first"), PathBuf::from("/second")]
        );
        attempted.clear();
        assert!(
            select_valid_btrfs_mount_in("none /tmp tmpfs rw 0 0\n", |path| {
                attempted.push(path);
                std::future::ready(Ok(()))
            })
            .await
            .is_err()
        );
        assert!(
            attempted.is_empty(),
            "an ineligible entry must not be probed"
        );
    }

    #[test]
    fn fresh_selection_and_explicit_validation_agree_on_last_exact_stacked_entry() {
        let mounts = "/dev/old /hidden btrfs rw 0 0\n/dev/old /readonly btrfs rw 0 0\n/dev/old /replaced btrfs rw 0 0\nnone /hidden tmpfs rw 0 0\n/dev/new /readonly btrfs ro 0 0\n/dev/new /replaced btrfs rw 0 0\n/dev/third /later btrfs rw 0 0\n";
        let candidates = writable_btrfs_mounts_in(mounts);
        assert_eq!(candidates.len(), 2);
        assert_eq!(candidates[0].mount_point, "/replaced");
        assert_eq!(candidates[0].device, "/dev/new");
        assert_eq!(candidates[1].mount_point, "/later");
        assert!(validate_btrfs_mount_in(mounts, Path::new("/hidden")).is_err());
        assert!(validate_btrfs_mount_in(mounts, Path::new("/readonly")).is_err());
        for candidate in candidates {
            assert_eq!(
                validate_btrfs_mount_in(mounts, Path::new(&candidate.mount_point))
                    .unwrap()
                    .device,
                candidate.device
            );
        }
    }

    #[tokio::test]
    async fn selected_mount_requires_an_existing_absolute_directory() {
        let temp = tempfile::tempdir().unwrap();
        let missing = temp.path().join("missing");
        assert!(validate_btrfs_mount(&missing)
            .await
            .unwrap_err()
            .to_string()
            .contains("does not exist"));
        let file = temp.path().join("file");
        std::fs::write(&file, b"not a directory").unwrap();
        assert!(validate_btrfs_mount(&file)
            .await
            .unwrap_err()
            .to_string()
            .contains("not a directory"));
        assert!(validate_btrfs_mount(Path::new("relative"))
            .await
            .unwrap_err()
            .to_string()
            .contains("absolute"));
    }

    #[test]
    fn fresh_mount_candidates_are_writable_physical_btrfs_in_kernel_order() {
        let mounts = "/dev/mapper/first /mnt/first btrfs rw,relatime 0 0\n/dev/sda /mnt/ro btrfs ro 0 0\n/dev/loop0 /mnt/loop btrfs rw 0 0\nnone /mnt/nondevice btrfs rw 0 0\n/dev/sdb /mnt/ext ext4 rw 0 0\n/dev/mapper/second /mnt/with\\040spaces btrfs rw 0 0\n";
        let candidates = writable_btrfs_mounts_in(mounts);
        assert_eq!(candidates.len(), 2);
        assert_eq!(candidates[0].device, "/dev/mapper/first");
        assert_eq!(candidates[1].mount_point, "/mnt/with spaces");
    }

    #[test]
    fn selected_mount_errors_remain_distinct_and_do_not_select_an_alternative() {
        let mounts =
            "/dev/a /valid btrfs rw 0 0\n/dev/b /ext ext4 rw 0 0\n/dev/c /readonly btrfs ro 0 0\n";
        for (path, message) in [
            ("/missing", "not mounted"),
            ("/ext", "not btrfs"),
            ("/readonly", "read-only"),
            ("/valid/subdir", "not mounted"),
        ] {
            assert!(validate_btrfs_mount_in(mounts, Path::new(path))
                .unwrap_err()
                .to_string()
                .contains(message));
        }
        assert_eq!(
            validate_btrfs_mount_in(mounts, Path::new("/valid"))
                .unwrap()
                .device,
            "/dev/a"
        );
    }

    #[test]
    fn selected_mount_decodes_spaces_and_checks_last_exact_entry() {
        assert_eq!(
            validate_btrfs_mount_in(
                "/dev/a /with\\040spaces btrfs rw 0 0\n",
                Path::new("/with spaces")
            )
            .unwrap()
            .mount_point,
            "/with spaces"
        );
        assert!(validate_btrfs_mount_in(
            "/dev/a /mount btrfs rw 0 0\n/dev/b /mount ext4 rw 0 0\n",
            Path::new("/mount")
        )
        .unwrap_err()
        .to_string()
        .contains("not btrfs"));
    }

    static REAL_BTRFS_TEST_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

    async fn lock_real_btrfs_test() -> tokio::sync::MutexGuard<'static, ()> {
        REAL_BTRFS_TEST_LOCK.lock().await
    }

    #[tokio::test]
    async fn filesystem_usage_probe_drains_both_pipes_and_preserves_exit_status() {
        let mut command = Command::new("sh");
        command.args([
            "-c",
            "printf '%200000s' o; printf '%200000s' e >&2; exit 7",
            "_",
        ]);

        let output = tokio::time::timeout(
            Duration::from_secs(5),
            run_filesystem_usage_command(&mut command, Path::new("/mnt/test")),
        )
        .await
        .expect("both output pipes must drain without deadlocking")
        .expect("a nonzero child exit must still return its output");

        let mut expected_stdout = vec![b' '; 200_000];
        expected_stdout[199_999] = b'o';
        let mut expected_stderr = vec![b' '; 200_000];
        expected_stderr[199_999] = b'e';
        assert_eq!(output.stdout.len(), 200_000);
        assert_eq!(output.stderr.len(), 200_000);
        assert_eq!(output.stdout, expected_stdout);
        assert_eq!(output.stderr, expected_stderr);
        assert_eq!(output.status.code(), Some(7));
    }

    #[tokio::test]
    async fn filesystem_usage_probe_preserves_spawn_error_context() {
        let temp = tempfile::tempdir().unwrap();
        let mut command = Command::new(temp.path().join("missing-btrfs"));
        let error = run_filesystem_usage_command(&mut command, Path::new("/mnt/test"))
            .await
            .expect_err("a nonexistent probe executable must fail");

        assert!(format!("{error:#}").contains("failed to execute btrfs filesystem usage"));
        assert_eq!(
            error.downcast_ref::<std::io::Error>().map(|err| err.kind()),
            Some(std::io::ErrorKind::NotFound)
        );
    }

    #[tokio::test]
    async fn health_probe_waits_for_cancelled_child_to_be_reaped_before_starting() {
        let temp = tempfile::tempdir().unwrap();
        let first_pid_path = temp.path().join("first-probe.pid");
        let first_pid_output = first_pid_path.clone();
        let first = tokio::spawn(crate::health_probe::scope(async move {
            let mut command = Command::new("sh");
            command
                .args(["-c", "printf '%s\\n' \"$$\" > \"$1\"; exec sleep 30", "_"])
                .arg(first_pid_output);
            run_filesystem_usage_command(&mut command, Path::new("/mnt/test")).await
        }));
        let first_pid = tokio::time::timeout(Duration::from_secs(5), async {
            loop {
                if let Ok(pid) = tokio::fs::read_to_string(&first_pid_path).await {
                    if let Ok(pid) = pid.trim().parse::<u32>() {
                        break pid;
                    }
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .expect("first probe should record its pid before cancellation");
        let first_proc = PathBuf::from(format!("/proc/{first_pid}"));
        let first_proc_for_second = first_proc.clone();
        let second_started_path = temp.path().join("second-probe.started");
        let second_started_output = second_started_path.clone();
        let (ready_tx, ready_rx) = tokio::sync::oneshot::channel();
        let second = tokio::spawn(crate::health_probe::scope(async move {
            let mut command = Command::new("sh");
            command
                .args([
                    "-c",
                    "if [ -e \"$1\" ]; then printf 'first-present\\n'; else printf 'first-reaped\\n'; fi; printf started > \"$2\"",
                    "_",
                ])
                .arg(first_proc_for_second)
                .arg(second_started_output);
            ready_tx.send(()).unwrap();
            run_deleted_subvolumes_command(&mut command, Path::new("/mnt/test")).await
        }));
        ready_rx
            .await
            .expect("second probe task should be scheduled");
        tokio::time::sleep(Duration::from_millis(100)).await;
        let first_was_live = first_proc.exists();
        let second_started_before_cancel = second_started_path.exists();

        first.abort();
        assert!(first
            .await
            .expect_err("first probe caller should be aborted")
            .is_cancelled());
        let output = tokio::time::timeout(Duration::from_secs(5), second)
            .await
            .expect("second probe must complete after the canceled child is reaped")
            .expect("second probe task should finish normally")
            .expect("second probe should return its output");

        assert!(
            first_was_live,
            "first probe must remain live until cancellation"
        );
        assert!(
            !second_started_before_cancel,
            "another read-only probe must not start while the first child is live"
        );
        assert!(output.status.success());
        assert_eq!(output.stdout, b"first-reaped\n");
        assert!(second_started_path.exists());
    }

    #[tokio::test]
    async fn stalled_health_probe_does_not_block_business_queries() {
        let temp = tempfile::tempdir().unwrap();
        let pid_path = temp.path().join("health.pid");
        let child_pid_path = pid_path.clone();
        let health = tokio::spawn(crate::health_probe::scope(async move {
            let mut command = Command::new("sh");
            command
                .args(["-c", r#"printf '%s\n' "$$" > "$1"; exec sleep 30"#, "_"])
                .arg(child_pid_path);
            run_filesystem_usage_command(&mut command, Path::new("/mnt/test")).await
        }));
        let pid = tokio::time::timeout(Duration::from_secs(5), async {
            loop {
                if let Ok(text) = tokio::fs::read_to_string(&pid_path).await {
                    if let Ok(pid) = text.trim().parse::<u32>() {
                        break pid;
                    }
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .expect("health probe must start before testing business isolation");
        let mut results = Vec::new();
        for deleted in [false, true] {
            let mut command = Command::new("sh");
            command.args(["-c", r#"printf 'business-ready\n'"#, "_"]);
            results.push(
                tokio::time::timeout(Duration::from_secs(2), async {
                    if deleted {
                        run_deleted_subvolumes_command(&mut command, Path::new("/mnt/test")).await
                    } else {
                        run_filesystem_usage_command(&mut command, Path::new("/mnt/test")).await
                    }
                })
                .await,
            );
        }
        let proc_entry = PathBuf::from(format!("/proc/{pid}"));
        let health_was_live = proc_entry.exists();
        health.abort();
        assert!(health.await.unwrap_err().is_cancelled());
        for _ in 0..100 {
            if !proc_entry.exists() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        assert!(
            !proc_entry.exists(),
            "health child must be reaped after cancellation"
        );
        assert!(
            health_was_live,
            "business queries must finish while the health probe is live"
        );
        for result in results {
            let output = result
                .expect("a stalled health probe must not queue business queries")
                .expect("business query must return its output");
            assert!(output.status.success());
            assert_eq!(output.stdout, b"business-ready\n");
        }
    }

    #[tokio::test]
    async fn cancelled_health_owner_does_not_queue_business_queries() {
        let (held_tx, held_rx) = tokio::sync::oneshot::channel();
        let (release_tx, release_rx) = tokio::sync::oneshot::channel();
        let caller = tokio::spawn(crate::health_probe::scope(async move {
            let slot = crate::health_probe::acquire_slot().await;
            // Model an owner whose child remains in a kernel wait after cancellation.
            let owner = tokio::spawn(async move {
                let _slot = slot;
                release_rx.await.unwrap();
            });
            held_tx.send(owner).unwrap();
            std::future::pending::<()>().await;
        }));
        let owner = tokio::time::timeout(Duration::from_secs(5), held_rx)
            .await
            .expect("health owner must acquire capacity")
            .unwrap();
        caller.abort();
        assert!(caller.await.unwrap_err().is_cancelled());

        let temp = tempfile::tempdir().unwrap();
        let started = temp.path().join("next-health.started");
        let started_output = started.clone();
        let (ready_tx, ready_rx) = tokio::sync::oneshot::channel();
        let next_health = tokio::spawn(crate::health_probe::scope(async move {
            let mut command = Command::new("sh");
            command
                .args(["-c", r#"printf started > "$1""#, "_"])
                .arg(started_output);
            ready_tx.send(()).unwrap();
            run_deleted_subvolumes_command(&mut command, Path::new("/mnt/test")).await
        }));
        ready_rx.await.unwrap();
        let mut results = Vec::new();
        for deleted in [false, true] {
            let mut command = Command::new("sh");
            command.args(["-c", "printf business-ready", "_"]);
            results.push(
                tokio::time::timeout(Duration::from_secs(1), async {
                    if deleted {
                        run_deleted_subvolumes_command(&mut command, Path::new("/mnt/test")).await
                    } else {
                        run_filesystem_usage_command(&mut command, Path::new("/mnt/test")).await
                    }
                })
                .await,
            );
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
        let health_started_while_held = started.exists();
        release_tx.send(()).unwrap();
        owner.await.unwrap();
        let health_output = tokio::time::timeout(Duration::from_secs(5), next_health)
            .await
            .expect("next health child must finish after owner releases capacity")
            .unwrap()
            .unwrap();

        assert!(
            !health_started_while_held,
            "health capacity must remain occupied through owner cleanup"
        );
        assert!(health_output.status.success());
        assert!(started.exists());
        for result in results {
            let output = result
                .expect("business queries must bypass a canceled health owner")
                .unwrap();
            assert!(output.status.success());
            assert_eq!(output.stdout, b"business-ready");
        }
    }

    #[tokio::test]
    async fn cancelled_filesystem_usage_probe_kills_and_reaps_child() {
        assert_cancelled_probe_is_reaped(false).await;
        crate::health_probe::scope(assert_cancelled_probe_is_reaped(false)).await;
    }

    #[tokio::test]
    async fn cancelled_deleted_subvolumes_probe_kills_and_reaps_child() {
        assert_cancelled_probe_is_reaped(true).await;
        crate::health_probe::scope(assert_cancelled_probe_is_reaped(true)).await;
    }

    async fn assert_cancelled_probe_is_reaped(list_deleted: bool) {
        let temp = tempfile::tempdir().unwrap();
        let pid_path = temp.path().join("btrfs-child.pid");
        let mut command = Command::new("sh");
        command
            .args(["-c", "echo $$ > \"$1\"; exec sleep 30", "_"])
            .arg(&pid_path);

        let mut probe = Box::pin(async {
            if list_deleted {
                run_deleted_subvolumes_command(&mut command, Path::new("/mnt/test")).await
            } else {
                run_filesystem_usage_command(&mut command, Path::new("/mnt/test")).await
            }
        });
        let pid = tokio::select! {
            result = &mut probe => panic!("probe unexpectedly completed: {result:?}"),
            pid = tokio::time::timeout(Duration::from_secs(5), async {
                loop {
                    if let Ok(pid) = tokio::fs::read_to_string(&pid_path).await {
                        if let Ok(pid) = pid.trim().parse::<u32>() {
                            break pid;
                        }
                    }
                    tokio::time::sleep(Duration::from_millis(10)).await;
                }
            }) => pid.expect("shim should record its pid before cancellation"),
        };
        let cancel_started = std::time::Instant::now();
        let result = tokio::time::timeout(Duration::from_millis(10), probe).await;
        assert!(
            result.is_err(),
            "the injected probe child should exceed the deadline"
        );

        let proc_entry = PathBuf::from(format!("/proc/{pid}"));
        for _ in 0..100 {
            if !proc_entry.exists() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        assert!(
            !proc_entry.exists(),
            "timed out btrfs child {pid} should be reaped after {:?}; status: {:?}; stat: {:?}",
            cancel_started.elapsed(),
            std::fs::read_to_string(proc_entry.join("status")),
            std::fs::read_to_string(proc_entry.join("stat")),
        );
    }

    // NOTE: Real-btrfs tests require root, btrfs-progs, and the same mounted
    // test filesystem. The shared lock also covers the complete lifetime of
    // process-wide PATH shims, so `cargo test -- --ignored` is concurrency-safe.

    #[tokio::test]
    #[ignore = "requires root + btrfs filesystem"]
    async fn create_and_delete_subvolume() {
        let _test_guard = lock_real_btrfs_test().await;
        let path = PathBuf::from("/mnt/btrfs-workspace/test-subvol-unit");
        // Clean up from prior runs
        let _ = delete_subvolume(&path).await;

        create_subvolume(&path)
            .await
            .expect("create_subvolume failed");
        assert!(path.exists());

        delete_subvolume(&path)
            .await
            .expect("delete_subvolume failed");
        assert!(!path.exists());
    }

    #[tokio::test]
    #[ignore = "requires root + btrfs filesystem"]
    async fn create_readonly_snapshot() {
        let _test_guard = lock_real_btrfs_test().await;
        let src = PathBuf::from("/mnt/btrfs-workspace/test-snap-src");
        let dst = PathBuf::from("/mnt/btrfs-workspace/test-snap-dst-ro");
        let _ = delete_subvolume(&dst).await;
        let _ = delete_subvolume(&src).await;

        create_subvolume(&src).await.expect("create src subvolume");
        create_snapshot(&src, &dst, true)
            .await
            .expect("create readonly snapshot");
        assert!(dst.exists());

        // Cleanup
        let _ = delete_subvolume(&dst).await;
        let _ = delete_subvolume(&src).await;
    }

    #[tokio::test]
    #[ignore = "requires root + btrfs filesystem"]
    async fn create_writable_snapshot() {
        let _test_guard = lock_real_btrfs_test().await;
        let src = PathBuf::from("/mnt/btrfs-workspace/test-snap-src-w");
        let dst = PathBuf::from("/mnt/btrfs-workspace/test-snap-dst-rw");
        let _ = delete_subvolume(&dst).await;
        let _ = delete_subvolume(&src).await;

        create_subvolume(&src).await.expect("create src subvolume");
        create_snapshot(&src, &dst, false)
            .await
            .expect("create writable snapshot");
        assert!(dst.exists());

        // Cleanup
        let _ = delete_subvolume(&dst).await;
        let _ = delete_subvolume(&src).await;
    }

    #[tokio::test]
    #[ignore = "requires root + btrfs filesystem"]
    async fn diff_between_two_snapshots() {
        let _test_guard = lock_real_btrfs_test().await;
        let src = PathBuf::from("/mnt/btrfs-workspace/test-diff-src");
        let snap1 = PathBuf::from("/mnt/btrfs-workspace/test-diff-snap1");
        let snap2 = PathBuf::from("/mnt/btrfs-workspace/test-diff-snap2");
        // Cleanup prior
        let _ = delete_subvolume(&snap2).await;
        let _ = delete_subvolume(&snap1).await;
        let _ = delete_subvolume(&src).await;

        create_subvolume(&src).await.unwrap();
        create_snapshot(&src, &snap1, true).await.unwrap();
        // Modify src
        tokio::fs::write(src.join("newfile.txt"), "hello")
            .await
            .unwrap();
        create_snapshot(&src, &snap2, true).await.unwrap();

        let entries = diff_between_snapshots(&snap1, &snap2).await.unwrap();
        assert!(!entries.is_empty());

        // Cleanup
        let _ = delete_subvolume(&snap2).await;
        let _ = delete_subvolume(&snap1).await;
        let _ = delete_subvolume(&src).await;
    }

    #[tokio::test]
    #[ignore = "requires root + btrfs filesystem"]
    async fn diff_against_live_workspace() {
        let _test_guard = lock_real_btrfs_test().await;
        let base = PathBuf::from("/mnt/btrfs-workspace");
        let src = base.join("test-diff-live-src");
        let snap1 = base.join("test-diff-live-snap1");
        // Cleanup prior
        let _ = delete_subvolume(&snap1).await;
        let _ = delete_subvolume(&src).await;

        create_subvolume(&src).await.unwrap();
        create_snapshot(&src, &snap1, true).await.unwrap();
        // Modify the live subvolume after snapshot
        tokio::fs::write(src.join("live-change.txt"), "world")
            .await
            .unwrap();

        let entries = diff_against_live(
            &snap1,
            &src,
            &base.join(DIFF_TMP_DIR_NAME).join("test-diff-live-src"),
            &base,
        )
        .await
        .unwrap();
        assert!(!entries.is_empty());

        // Cleanup
        let _ = delete_subvolume(&snap1).await;
        let _ = delete_subvolume(&src).await;
    }

    #[tokio::test]
    #[ignore = "requires root + btrfs filesystem"]
    async fn get_fs_usage() {
        let _test_guard = lock_real_btrfs_test().await;
        let (total, used) = get_filesystem_usage(Path::new("/mnt/btrfs-workspace"))
            .await
            .unwrap();
        assert!(total > 0);
        assert!(used <= total);
    }

    #[test]
    fn parse_btrfs_diff_output_handles_common_ops() {
        // Use real `btrfs receive --dump` format: rename uses "dest=" syntax
        let output = "snapshot  ./snap  uuid=abc transid=42\nmkfile  ./snap/src/main.rs\nunlink  ./snap/old.txt\nrename  ./snap/old_name  dest=./snap/new_name\nwrite   ./snap/src/lib.rs\nmkdir   ./snap/new_dir\nrmdir   ./snap/old_dir\ntruncate  ./snap/data.bin\nupdate_extent  ./snap/src/config.rs  offset=0 len=128\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 8);
        assert_eq!(entries[0].change_type, ChangeType::Added); // mkfile
        assert_eq!(entries[0].path, "src/main.rs");
        assert_eq!(entries[1].change_type, ChangeType::Deleted); // unlink
        assert_eq!(entries[2].change_type, ChangeType::Renamed); // rename (real rename, not temp)
        assert_eq!(entries[3].change_type, ChangeType::Modified); // write
        assert_eq!(entries[4].change_type, ChangeType::Added); // mkdir
        assert_eq!(entries[5].change_type, ChangeType::Deleted); // rmdir
        assert_eq!(entries[6].change_type, ChangeType::Modified); // truncate
        assert_eq!(entries[7].change_type, ChangeType::Modified); // update_extent
    }

    #[test]
    fn parse_btrfs_diff_deleted_tree_keeps_the_original_parent() {
        // The outer directory can be removed before its former child is emptied.
        let output = "snapshot ./s2 uuid=abc transid=3\n\
                      rename ./s2/dir dest=./s2/o257-2414-0\n\
                      rename ./s2/o257-2414-0/sub dest=./s2/o258-2414-0\n\
                      rmdir ./s2/o257-2414-0\n\
                      unlink ./s2/o258-2414-0/deep.txt\n\
                      rmdir ./s2/o258-2414-0\n\
                      unlink ./s2/plain.txt\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 4, "{entries:?}");
        for (entry, expected) in entries.iter().zip([
            ("dir", Some("directory")),
            ("dir/sub/deep.txt", None),
            ("dir/sub", Some("directory")),
            ("plain.txt", None),
        ]) {
            assert_eq!((entry.path.as_str(), entry.detail.as_deref()), expected);
            assert_eq!(entry.change_type, ChangeType::Deleted);
        }
    }

    #[test]
    fn parse_btrfs_diff_deleted_tree_keeps_moves_and_literal_names() {
        let output = "snapshot ./s2 uuid=abc transid=3\n\
                      rename ./s2/old dest=./s2/o257-2414-0\n\
                      rename ./s2/o257-2414-0/kept dest=./s2/outside\n\
                      rmdir ./s2/o257-2414-0/sub\n\
                      rmdir ./s2/o257-2414-0\n\
                      rename ./s2/real dest=./s2/o257-2414-0\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 4, "{entries:?}");
        assert_eq!(entries[0].detail.as_deref(), Some("old/kept → outside"));
        assert_eq!(entries[1].path, "old/sub");
        assert_eq!(entries[2].path, "old");
        assert_eq!(entries[3].change_type, ChangeType::Renamed);
        assert_eq!(entries[3].detail.as_deref(), Some("real → o257-2414-0"));
    }

    #[test]
    fn parse_btrfs_diff_deleted_tree_keeps_a_move_of_a_temp_shaped_child() {
        let output = "snapshot ./s2 uuid=abc transid=3\n\
                      rename ./s2/old dest=./s2/o257-2414-0\n\
                      rename ./s2/o257-2414-0/o260-2414-0 dest=./s2/retained\n\
                      rmdir ./s2/o257-2414-0\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 2, "{entries:?}");
        assert_eq!(entries[0].change_type, ChangeType::Renamed);
        assert_eq!(entries[0].path, "retained");
        assert_eq!(
            entries[0].detail.as_deref(),
            Some("old/o260-2414-0 → retained")
        );
        assert_eq!(entries[1].change_type, ChangeType::Deleted);
        assert_eq!(entries[1].path, "old");
    }

    #[test]
    fn parse_btrfs_diff_move_into_new_directory_resolves_temp_dir_prefix() {
        // Moving an existing file into a directory created after the snapshot:
        // btrfs send links into o265-133-0/moveme before renaming o265-133-0 to newdir.
        let output = "snapshot ./s2 uuid=abc transid=3\n\
                      mkdir ./s2/o265-133-0\n\
                      link ./s2/o265-133-0/moveme dest=moveme\n\
                      unlink ./s2/moveme\n\
                      chmod ./s2/o265-133-0/moveme mode=644\n\
                      rename ./s2/o265-133-0 dest=./s2/newdir\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 2, "{entries:?}");
        assert_eq!(entries[0].change_type, ChangeType::Added);
        assert_eq!(entries[0].path, "newdir");
        assert_eq!(entries[0].detail.as_deref(), Some("directory"));
        assert_eq!(entries[1].change_type, ChangeType::Renamed);
        assert_eq!(entries[1].path, "newdir/moveme");
        assert_eq!(entries[1].detail.as_deref(), Some("moveme → newdir/moveme"));
    }

    #[test]
    fn parse_btrfs_diff_nested_new_dirs_and_hardlink_resolve_temp_prefixes() {
        let output = "snapshot ./s2 uuid=abc transid=3\n\
                      mkdir ./s2/o265-133-0\n\
                      mkdir ./s2/o265-133-0/o266-133-0\n\
                      link ./s2/o265-133-0/o266-133-0/moveme dest=moveme\n\
                      unlink ./s2/moveme\n\
                      link ./s2/o265-133-0/o266-133-0/hl dest=seed\n\
                      rename ./s2/o265-133-0/o266-133-0 dest=./s2/o265-133-0/sub\n\
                      rename ./s2/o265-133-0 dest=./s2/newdir\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 4, "{entries:?}");
        assert_eq!(entries[0].path, "newdir");
        assert_eq!(entries[1].path, "newdir/sub");
        assert_eq!(entries[2].change_type, ChangeType::Renamed);
        assert_eq!(entries[2].path, "newdir/sub/moveme");
        assert_eq!(
            entries[2].detail.as_deref(),
            Some("moveme → newdir/sub/moveme")
        );
        assert_eq!(entries[3].change_type, ChangeType::Added);
        assert_eq!(entries[3].path, "newdir/sub/hl");
        assert_eq!(entries[3].detail.as_deref(), Some("hardlink"));
    }

    #[test]
    fn parse_btrfs_diff_overwrite_rename_suppresses_displaced_temp_inode() {
        // `mv A B` where B existed in the parent snapshot: btrfs send orphanizes
        // B to a temporary inode name, moves A into B, then unlinks the temp ref.
        let output = "snapshot ./s2 uuid=abc transid=3\n\
                      rename ./s2/B dest=./s2/o261-131-0\n\
                      link ./s2/B dest=A\n\
                      unlink ./s2/A\n\
                      chmod ./s2/B mode=644\n\
                      unlink ./s2/o261-131-0\n\
                      rename ./s2/sub/D dest=./s2/sub/o262-131-0\n\
                      rename ./s2/sub/C dest=./s2/sub/D\n\
                      unlink ./s2/sub/o262-131-0\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 2, "{entries:?}");
        assert_eq!(entries[0].change_type, ChangeType::Renamed);
        assert_eq!(entries[0].path, "B");
        assert_eq!(entries[0].detail.as_deref(), Some("A → B"));
        assert_eq!(entries[1].change_type, ChangeType::Renamed);
        assert_eq!(entries[1].path, "sub/D");
        assert_eq!(entries[1].detail.as_deref(), Some("sub/C → sub/D"));
    }

    #[test]
    fn parse_btrfs_diff_staged_chain_rename_resolves_original_source() {
        // `mv B C && mv A B`: btrfs send stages B at a temp ref before renaming it to C.
        let output = "snapshot ./s2 uuid=abc transid=3\n\
                      rename ./s2/B dest=./s2/o261-131-0\n\
                      rename ./s2/A dest=./s2/B\n\
                      rename ./s2/o261-131-0 dest=./s2/C\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 2, "{entries:?}");
        assert_eq!(entries[0].change_type, ChangeType::Renamed);
        assert_eq!(entries[0].path, "B");
        assert_eq!(entries[0].detail.as_deref(), Some("A → B"));
        assert_eq!(entries[1].change_type, ChangeType::Renamed);
        assert_eq!(entries[1].path, "C");
        assert_eq!(entries[1].detail.as_deref(), Some("B → C"));
    }

    #[test]
    fn parse_btrfs_diff_output_mapper_resolves_temp_inodes() {
        let output = "snapshot  ./msg1-step1  uuid=abc transid=42\n\
                       mkfile    ./msg1-step1/o261-118-0\n\
                       rename    ./msg1-step1/o261-118-0  dest=./msg1-step1/src/lib.rs\n\
                       update_extent  ./msg1-step1/src/lib.rs  offset=0 len=84\n\
                       utimes    ./msg1-step1/src/lib.rs\n\
                       update_extent  ./msg1-step1/src/main.rs  offset=0 len=50\n\
                       mkfile    ./msg1-step1/o262-119-0\n\
                       rename    ./msg1-step1/o262-119-0  dest=./msg1-step1/.gitignore\n\
                       utimes    ./msg1-step1/\n";
        let entries = parse_btrfs_diff_output(output).unwrap();

        assert_eq!(entries.len(), 3, "entries: {:?}", entries);
        assert_eq!(entries[0].path, "src/lib.rs");
        assert_eq!(entries[0].change_type, ChangeType::Added);
        assert_eq!(entries[1].path, "src/main.rs");
        assert_eq!(entries[1].change_type, ChangeType::Modified);
        assert_eq!(entries[2].path, ".gitignore");
        assert_eq!(entries[2].change_type, ChangeType::Added);
    }

    #[test]
    fn parse_btrfs_diff_preserves_dump_escaped_paths() {
        // Captured from btrfs-progs 7.1 receive --dump using a synthetic v1 stream.
        let output: String =
            serde_json::from_str(include_str!("../../tests/fixtures/escaped-paths.json")).unwrap();
        let entries = parse_btrfs_diff_output(&output).unwrap();
        assert_eq!(
            entries.len(),
            8,
            "distinct paths must not collapse: {entries:?}"
        );
        for path in [
            "report one.txt",
            "report two.txt",
            "trailing ",
            "tab\tline\n",
            "slash\\name",
            "中文.txt",
        ] {
            let entry = entries.iter().find(|entry| entry.path == path).unwrap();
            assert_eq!(entry.change_type, ChangeType::Added);
        }
        let renamed = entries
            .iter()
            .find(|entry| entry.path == "new name")
            .unwrap();
        assert_eq!(renamed.change_type, ChangeType::Renamed);
        assert_eq!(
            renamed.detail.as_deref(),
            Some("hasdest=name old → new name")
        );
        let moved = entries
            .iter()
            .find(|entry| entry.path == "moved name")
            .unwrap();
        assert_eq!(moved.change_type, ChangeType::Renamed);
        assert_eq!(moved.detail.as_deref(), Some("old name → moved name"));
    }

    #[test]
    fn parse_btrfs_diff_resolves_escaped_temp_renames_and_operations() {
        let output = concat!(
            "snapshot ./snap uuid=abc transid=1\n",
            "mkfile ./snap/o261-118-0\n",
            "rename ./snap/o261-118-0 dest=./snap/new\\ file\n",
            "update_extent ./snap/new\\ file offset=0 len=2\n",
            "write ./snap/modified\\ file offset=0 len=2\n",
            "truncate ./snap/modified\\ file size=2\n",
            "unlink ./snap/deleted\\ file\n",
            "rmdir ./snap/deleted\\ dir\n",
            "mkdir ./snap/added\\ dir\n",
            "symlink ./snap/added\\ link dest=target\\ path\n",
        );
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 6);
        for (path, kind) in [
            ("new file", ChangeType::Added),
            ("modified file", ChangeType::Modified),
            ("deleted file", ChangeType::Deleted),
            ("deleted dir", ChangeType::Deleted),
            ("added dir", ChangeType::Added),
            ("added link", ChangeType::Added),
        ] {
            assert_eq!(
                entries
                    .iter()
                    .find(|entry| entry.path == path)
                    .unwrap()
                    .change_type,
                kind
            );
        }
    }

    #[test]
    fn dump_path_tokens_decode_controls_and_keep_unknown_escapes() {
        let first_token = |token| super::first_token(token, "mkfile", "path");
        assert_eq!(
            first_token(r"  a\ab\bc\ed\fe\nf\rg\th\vi\ j\\k\001\177  size=1").unwrap(),
            "a\x07b\x08c\x1bd\x0ce\nf\rg\th\x0bi j\\k\x01\x7f"
        );
        assert_eq!(first_token("name\\ ").unwrap(), "name ");
        assert_eq!(
            first_token(r"literal\q\04\400").unwrap(),
            r"literal\q\04\400"
        );
        assert_eq!(first_token("name\\").unwrap(), "name\\");
        assert_eq!(first_token("\t \n").unwrap(), "");
    }

    #[test]
    fn parse_btrfs_diff_rejects_non_utf8_paths_instead_of_merging() {
        // Real dump: distinct invalid bytes and a valid replacement character.
        let output: String =
            serde_json::from_str(include_str!("../../tests/fixtures/non-utf8-paths.json")).unwrap();
        let error = parse_btrfs_diff_output(&output).unwrap_err();
        assert!(
            error.to_string().contains("cannot be represented as UTF-8"),
            "{error:#}"
        );
        assert!(error.to_string().contains(r"bad\\377"), "{error:#}");
    }

    #[test]
    fn parse_btrfs_diff_preserves_valid_replacement_and_literal_escapes() {
        let output = concat!(
            "snapshot ./snap uuid=abc transid=1\n",
            "mkfile ./snap/bad\\357\\277\\275\n",
            "mkfile ./snap/bad\\\\377\n",
            "mkfile ./snap/bad\\\\376\n",
        );
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 3);
        for path in ["bad�", r"bad\377", r"bad\376"] {
            assert!(
                entries.iter().any(|entry| entry.path == path),
                "{entries:?}"
            );
        }
        for escaped_byte in [r"\377", r"\376"] {
            let invalid = format!("{output}mkfile ./snap/bad{escaped_byte}\n");
            assert!(parse_btrfs_diff_output(&invalid).is_err());
        }
    }

    #[test]
    fn parse_btrfs_diff_propagates_non_utf8_errors_from_all_path_slots() {
        for (operation, field) in [
            (r"snapshot ./bad\377 uuid=abc transid=1", "path"),
            (r"mkfile ./snap/bad\377", "path"),
            (r"mkdir ./snap/bad\377", "path"),
            (r"symlink ./snap/bad\377 dest=valid", "path"),
            (r"rename ./snap/bad\377 dest=./snap/valid", "source"),
            (r"rename ./snap/valid dest=./snap/bad\377", "destination"),
            (r"link ./snap/bad\377 dest=valid", "source"),
            (r"link ./snap/valid dest=bad\377", "destination"),
            (r"unlink ./snap/bad\377", "path"),
            (r"rmdir ./snap/bad\377", "path"),
            (r"update_extent ./snap/bad\377 offset=0 len=1", "path"),
            (r"write ./snap/bad\377 offset=0 len=1", "path"),
            (r"truncate ./snap/bad\377 size=1", "path"),
            (
                r"clone ./snap/bad\377 offset=0 len=1 from=./snap/src clone_offset=0",
                "path",
            ),
            (r"mknod ./snap/bad\377 mode=20644 dev=0x103", "path"),
            (r"mkfifo ./snap/bad\377", "path"),
            (r"mksock ./snap/bad\377", "path"),
            (r"chmod ./snap/bad\377 mode=755", "path"),
            (r"chown ./snap/bad\377 gid=0 uid=0", "path"),
            (r"set_xattr ./snap/bad\377 name=user.k data=v len=1", "path"),
            (r"remove_xattr ./snap/bad\377 name=user.k", "path"),
        ] {
            let output = format!("snapshot ./snap uuid=abc transid=1\n{operation}\n");
            let error = parse_btrfs_diff_bytes(output.as_bytes()).unwrap_err();
            let Some(DiffError::UnsupportedWorkspacePath {
                operation: actual_operation,
                field: actual_field,
                token,
            }) = error.downcast_ref::<DiffError>()
            else {
                panic!("expected a typed path error for {operation}: {error:#}");
            };
            assert_eq!(
                *actual_operation,
                operation.split_whitespace().next().unwrap()
            );
            assert_eq!(*actual_field, field);
            assert!(token.ends_with(r"bad\377"), "{operation}: {token:?}");
            assert!(
                error.to_string().contains(&format!(
                    "{actual_operation} {field} cannot be represented as UTF-8"
                )),
                "{operation}: {error:#}"
            );
            assert!(error.to_string().contains(r"bad\\377"), "{error:#}");
        }
    }

    #[test]
    fn parse_btrfs_diff_ignores_raw_non_utf8_metadata() {
        // btrfs-progs 6.1 prints these attributes with %s / %.*s, unlike paths.
        let output = b"snapshot ./snap uuid=abc transid=1\n\
            mkfile ./snap/valid\\ file\n\
            set_xattr ./snap/valid\\ file name=user.\xff data=value len=5\n\
            set_xattr ./snap/valid\\ file name=user.value data=\xff len=1\n\
            remove_xattr ./snap/valid\\ file name=user.\xfe\n\
            clone ./snap/valid\\ file offset=0 len=1 from=./source/\xff clone_offset=0\n";
        let entries = parse_btrfs_diff_bytes(output).unwrap();
        assert_eq!(entries.len(), 1);
        assert_eq!(entries[0].path, "valid file");
        assert_eq!(entries[0].change_type, ChangeType::Added);

        // Lossy metadata decoding must never make an escaped invalid filename valid.
        let mut invalid = output.to_vec();
        invalid.extend_from_slice(b"mkfile ./snap/bad\\377\n");
        let error = parse_btrfs_diff_bytes(&invalid).unwrap_err();
        assert!(matches!(
            error.downcast_ref::<DiffError>(),
            Some(DiffError::UnsupportedWorkspacePath {
                operation: "mkfile",
                field: "path",
                ..
            })
        ));
    }

    #[test]
    fn parse_btrfs_diff_output_empty() {
        let entries = parse_btrfs_diff_output("").unwrap();
        assert!(entries.is_empty());
    }

    #[test]
    fn backup_path_for_appends_suffix() {
        assert_eq!(backup_path_for("/tmp/ws"), "/tmp/ws.pre-init-bak");
        assert_eq!(backup_path_for("/tmp/ws/"), "/tmp/ws.pre-init-bak");
    }

    /// Backup restores user data when symlink already replaced original (#673).
    #[tokio::test]
    async fn restore_swaps_symlink_back_to_backup() {
        let tmp = tempfile::tempdir().unwrap();
        let orig = tmp.path().join("ws");
        let bak = tmp.path().join("ws.pre-init-bak");
        let target = tmp.path().join("subvol");

        tokio::fs::create_dir(&bak).await.unwrap();
        tokio::fs::write(bak.join("foo.txt"), b"important")
            .await
            .unwrap();
        tokio::fs::create_dir(&target).await.unwrap();
        tokio::fs::symlink(&target, &orig).await.unwrap();

        let pinned = Arc::new(PinnedParent::open_for_workspace(orig.to_str().unwrap()).unwrap());
        let (_fd, identity) = pinned.open_backup_dir().unwrap();
        restore_original_from_backup_pinned(
            orig.to_str().unwrap(),
            &target,
            PinnedInitBackup::new(pinned, identity),
        )
        .await;

        assert!(!bak.exists(), "backup should be renamed away");
        assert!(orig.is_dir(), "original must be a real dir again");
        let payload = tokio::fs::read_to_string(orig.join("foo.txt"))
            .await
            .unwrap();
        assert_eq!(payload, "important");
    }

    /// TOCTOU racer: an empty foreign dir appears at original between rename
    /// and symlink. Backup must still restore (#673).
    #[tokio::test]
    async fn restore_clears_empty_racer_dir() {
        let tmp = tempfile::tempdir().unwrap();
        let orig = tmp.path().join("ws");
        let bak = tmp.path().join("ws.pre-init-bak");

        tokio::fs::create_dir(&bak).await.unwrap();
        tokio::fs::write(bak.join("foo.txt"), b"keep")
            .await
            .unwrap();
        tokio::fs::create_dir(&orig).await.unwrap();

        let pinned = Arc::new(PinnedParent::open_for_workspace(orig.to_str().unwrap()).unwrap());
        let (_fd, identity) = pinned.open_backup_dir().unwrap();
        let subvol = tmp.path().join("subvol");
        restore_original_from_backup_pinned(
            orig.to_str().unwrap(),
            &subvol,
            PinnedInitBackup::new(pinned, identity),
        )
        .await;

        assert!(!bak.exists());
        assert!(orig.join("foo.txt").exists(), "user data must be back");
    }

    /// Non-empty foreign dir at original must NOT be deleted; backup stays put.
    #[tokio::test]
    async fn restore_preserves_non_empty_foreign_dir_and_backup() {
        let tmp = tempfile::tempdir().unwrap();
        let orig = tmp.path().join("ws");
        let bak = tmp.path().join("ws.pre-init-bak");

        tokio::fs::create_dir(&bak).await.unwrap();
        tokio::fs::write(bak.join("foo.txt"), b"keep")
            .await
            .unwrap();
        tokio::fs::create_dir(&orig).await.unwrap();
        tokio::fs::write(orig.join("racer.txt"), b"foreign")
            .await
            .unwrap();

        let pinned = Arc::new(PinnedParent::open_for_workspace(orig.to_str().unwrap()).unwrap());
        let (_fd, identity) = pinned.open_backup_dir().unwrap();
        let subvol = tmp.path().join("subvol");
        restore_original_from_backup_pinned(
            orig.to_str().unwrap(),
            &subvol,
            PinnedInitBackup::new(pinned, identity),
        )
        .await;

        assert!(bak.exists(), "backup must be retained for manual recovery");
        assert!(orig.join("racer.txt").exists());
        assert!(bak.join("foo.txt").exists());
    }

    /// No backup -> noop, must not touch anything else.
    #[tokio::test]
    async fn restore_is_noop_when_backup_missing() {
        let tmp = tempfile::tempdir().unwrap();
        let orig = tmp.path().join("ws");
        tokio::fs::create_dir(&orig).await.unwrap();
        tokio::fs::write(orig.join("x"), b"y").await.unwrap();

        let pinned = Arc::new(PinnedParent::open_for_workspace(orig.to_str().unwrap()).unwrap());
        let (_, _, identity) = pinned.inspect_original_dir().unwrap();
        let subvol = tmp.path().join("subvol");
        restore_original_from_backup_pinned(
            orig.to_str().unwrap(),
            &subvol,
            PinnedInitBackup::new(pinned, identity),
        )
        .await;

        assert!(orig.join("x").exists());
    }

    /// Foreign .pre-init-bak must not be restored when owned_backup is None (#673).
    #[tokio::test]
    async fn cleanup_does_not_restore_unowned_backup() {
        let tmp = tempfile::tempdir().unwrap();
        let orig = tmp.path().join("ws");
        let bak = tmp.path().join("ws.pre-init-bak");
        let subvol = tmp.path().join("subvol");
        let snap = tmp.path().join("snap");

        tokio::fs::create_dir(&bak).await.unwrap();
        tokio::fs::write(bak.join("attacker.txt"), b"foreign")
            .await
            .unwrap();
        tokio::fs::create_dir(&orig).await.unwrap();
        tokio::fs::write(orig.join("user.txt"), b"real")
            .await
            .unwrap();
        tokio::fs::create_dir(&snap).await.unwrap();

        cleanup_init_storage_pinned(orig.to_str().unwrap(), &subvol, &snap, None, tmp.path()).await;

        assert!(orig.join("user.txt").exists(), "user data must remain");
        assert!(
            bak.join("attacker.txt").exists(),
            "foreign backup not restored"
        );
        assert!(!snap.exists(), "snap dir cleaned");
    }

    /// cleanup with owned_backup=None drops a leftover symlink we created in step 6.
    #[tokio::test]
    async fn cleanup_drops_leftover_symlink_when_unowned() {
        let tmp = tempfile::tempdir().unwrap();
        let orig = tmp.path().join("ws");
        let target = tmp.path().join("subvol");
        let snap = tmp.path().join("snap");

        tokio::fs::create_dir(&target).await.unwrap();
        tokio::fs::symlink(&target, &orig).await.unwrap();
        tokio::fs::create_dir(&snap).await.unwrap();

        cleanup_init_storage_pinned(orig.to_str().unwrap(), &target, &snap, None, tmp.path()).await;

        assert!(!orig.exists(), "leftover symlink dropped");
    }

    /// cleanup with owned_backup=None must preserve a foreign symlink whose
    /// target does not match subvol_path.
    #[tokio::test]
    async fn cleanup_preserves_foreign_symlink_when_unowned() {
        let tmp = tempfile::tempdir().unwrap();
        let orig = tmp.path().join("ws");
        let subvol = tmp.path().join("subvol");
        let foreign = tmp.path().join("foreign-live");
        let snap = tmp.path().join("snap");

        tokio::fs::create_dir(&subvol).await.unwrap();
        tokio::fs::create_dir(&foreign).await.unwrap();
        tokio::fs::write(foreign.join("keep.txt"), b"user-data")
            .await
            .unwrap();
        tokio::fs::symlink(&foreign, &orig).await.unwrap();
        tokio::fs::create_dir(&snap).await.unwrap();

        cleanup_init_storage_pinned(orig.to_str().unwrap(), &subvol, &snap, None, tmp.path()).await;

        let meta = tokio::fs::symlink_metadata(&orig).await;
        assert!(
            meta.is_ok_and(|m| m.file_type().is_symlink()),
            "foreign symlink must be preserved"
        );
        assert_eq!(tokio::fs::read_link(&orig).await.unwrap(), foreign);
        assert!(foreign.join("keep.txt").exists());
        assert!(!snap.exists(), "snap dir cleaned");
    }

    /// Foreign symlink at original must NOT be deleted when restoring a backup;
    /// both the foreign symlink and .pre-init-bak must remain intact.
    #[tokio::test]
    async fn restore_preserves_foreign_symlink_and_backup() {
        let tmp = tempfile::tempdir().unwrap();
        let orig = tmp.path().join("ws");
        let bak = tmp.path().join("ws.pre-init-bak");
        let subvol = tmp.path().join("subvol");
        let foreign = tmp.path().join("foreign-live");

        tokio::fs::create_dir(&bak).await.unwrap();
        tokio::fs::write(bak.join("foo.txt"), b"keep")
            .await
            .unwrap();
        tokio::fs::create_dir(&foreign).await.unwrap();
        tokio::fs::write(foreign.join("live.txt"), b"foreign")
            .await
            .unwrap();
        tokio::fs::symlink(&foreign, &orig).await.unwrap();

        let pinned = Arc::new(PinnedParent::open_for_workspace(orig.to_str().unwrap()).unwrap());
        let (_fd, identity) = pinned.open_backup_dir().unwrap();
        restore_original_from_backup_pinned(
            orig.to_str().unwrap(),
            &subvol,
            PinnedInitBackup::new(pinned, identity),
        )
        .await;

        let meta = tokio::fs::symlink_metadata(&orig).await;
        assert!(
            meta.is_ok_and(|m| m.file_type().is_symlink()),
            "foreign symlink must be preserved"
        );
        assert_eq!(tokio::fs::read_link(&orig).await.unwrap(), foreign);
        assert!(bak.exists(), "backup must be retained for manual recovery");
        assert!(bak.join("foo.txt").exists());
        assert!(foreign.join("live.txt").exists());
    }

    /// Missing-backup cleanup branch must NOT delete a foreign symlink at original.
    #[tokio::test]
    async fn restore_missing_backup_preserves_foreign_symlink() {
        let tmp = tempfile::tempdir().unwrap();
        let orig = tmp.path().join("ws");
        let bak = tmp.path().join("ws.pre-init-bak");
        let subvol = tmp.path().join("subvol");
        let foreign = tmp.path().join("foreign-live");

        tokio::fs::create_dir(&bak).await.unwrap();
        let pinned = Arc::new(PinnedParent::open_for_workspace(orig.to_str().unwrap()).unwrap());
        let (_fd, identity) = pinned.open_backup_dir().unwrap();
        tokio::fs::remove_dir(&bak).await.unwrap();

        tokio::fs::create_dir(&foreign).await.unwrap();
        tokio::fs::symlink(&foreign, &orig).await.unwrap();

        restore_original_from_backup_pinned(
            orig.to_str().unwrap(),
            &subvol,
            PinnedInitBackup::new(pinned, identity),
        )
        .await;

        let meta = tokio::fs::symlink_metadata(&orig).await;
        assert!(
            meta.is_ok_and(|m| m.file_type().is_symlink()),
            "foreign symlink must be preserved when backup is missing"
        );
        assert_eq!(tokio::fs::read_link(&orig).await.unwrap(), foreign);
    }

    /// owned_backup=Some(..) restores the verified backup over original (legit happy path).
    #[tokio::test]
    async fn cleanup_restores_owned_backup() {
        let tmp = tempfile::tempdir().unwrap();
        let orig = tmp.path().join("ws");
        let bak = tmp.path().join("ws.pre-init-bak");
        let target = tmp.path().join("subvol");
        let snap = tmp.path().join("snap");

        tokio::fs::create_dir(&bak).await.unwrap();
        tokio::fs::write(bak.join("user.txt"), b"keep")
            .await
            .unwrap();
        tokio::fs::create_dir(&target).await.unwrap();
        tokio::fs::symlink(&target, &orig).await.unwrap();
        tokio::fs::create_dir(&snap).await.unwrap();

        let pinned = Arc::new(PinnedParent::open_for_workspace(orig.to_str().unwrap()).unwrap());
        let (_fd, identity) = pinned.open_backup_dir().unwrap();
        cleanup_init_storage_pinned(
            orig.to_str().unwrap(),
            &target,
            &snap,
            Some(PinnedInitBackup::new(pinned, identity)),
            tmp.path(),
        )
        .await;

        assert!(orig.is_dir(), "original restored as real dir");
        assert!(orig.join("user.txt").exists(), "user data back at original");
        assert!(!bak.exists(), "backup consumed");
    }

    #[tokio::test]
    async fn delete_outcome_reports_uninspectable_path_as_failed() {
        let tmp = tempfile::tempdir().unwrap();
        let regular_file = tmp.path().join("regular-file");
        tokio::fs::write(&regular_file, b"not a directory")
            .await
            .unwrap();
        let child = regular_file.join("child");

        let outcome = delete_subvolume_outcome(&child).await;
        assert!(
            matches!(&outcome, SnapshotDeleteOutcome::Failed(_)),
            "ENOTDIR must not be reported as NotFound: {:?}",
            outcome
        );
    }

    #[tokio::test]
    async fn guarded_batch_reports_uninspectable_path_as_failed() {
        let tmp = tempfile::tempdir().unwrap();
        let regular_file = tmp.path().join("regular-file");
        tokio::fs::write(&regular_file, b"not a directory")
            .await
            .unwrap();
        let child = regular_file.join("child");

        let outcomes = delete_subvolumes_guarded(&[child], tmp.path()).await;
        assert!(
            matches!(outcomes.as_slice(), [SnapshotDeleteOutcome::Failed(_)]),
            "ENOTDIR must not be reported as NotFound: {:?}",
            outcomes
        );
    }

    #[tokio::test]
    async fn recovery_snapshot_scan_collects_directories_only() {
        let tmp = tempfile::tempdir().unwrap();
        let snapshot = tmp.path().join("snapshot");
        tokio::fs::create_dir(&snapshot).await.unwrap();
        tokio::fs::write(tmp.path().join("unexpected-file"), b"data")
            .await
            .unwrap();

        assert_eq!(
            recovery_snapshot_paths(tmp.path()).await.unwrap(),
            vec![snapshot]
        );
        assert!(recovery_snapshot_paths(&tmp.path().join("missing"))
            .await
            .unwrap()
            .is_empty());
    }

    #[test]
    fn parse_filesystem_usage_parses_output() {
        let output = r#"Overall:
    Device size:                 107374182400
    Device allocated:             10737418240
    Device unallocated:           96636764160
    Used:                          5368709120
"#;
        let (total, used) = parse_filesystem_usage(output).unwrap();
        assert_eq!(total, 107374182400);
        assert_eq!(used, 5368709120);
    }

    #[test]
    fn parse_filesystem_usage_with_free_estimated() {
        let output = r#"Overall:
    Device size:                  53686042624
    Device allocated:              2164260864
    Device unallocated:           51521781760
    Used:                             2121728
    Free (estimated):             52593926144      (min: 26833035264)
    Free (statfs, df):            52592877568
"#;
        let (total, used) = parse_filesystem_usage(output).unwrap();
        assert_eq!(total, 53686042624);
        // used should be total - free_estimated, NOT the raw Used field
        assert_eq!(used, 53686042624 - 52593926144);
        assert_eq!(used, 1092116480);
    }

    #[test]
    fn parse_filesystem_usage_free_estimated_without_min() {
        let output = r#"Overall:
    Device size:                  53686042624
    Device allocated:              2164260864
    Used:                             2121728
    Free (estimated):             52593926144
"#;
        let (total, used) = parse_filesystem_usage(output).unwrap();
        assert_eq!(total, 53686042624);
        assert_eq!(used, 53686042624 - 52593926144);
    }

    #[test]
    fn parse_filesystem_usage_missing_fields() {
        let output = "some random output\n";
        let (total, used) = parse_filesystem_usage(output).unwrap();
        assert_eq!(total, 0);
        assert_eq!(used, 0);
    }

    #[test]
    fn healthy_metadata_profile_keeps_deletion_risk_low() {
        let output = r#"Overall:
    Device size:                 1000
    Used:                         500
Metadata,DUP: Size: 1000, Used: 949
"#;
        let usage = parse_filesystem_usage_details(output).unwrap();
        assert_eq!(usage.metadata_profiles, vec![(1000, 949)]);
        assert_eq!(usage.deletion_risk(), SpaceRisk::Low);
    }

    #[test]
    fn missing_metadata_profile_fails_closed() {
        let output = r#"Overall:
    Device size:                 1000
    Used:                         500
"#;
        let usage = parse_filesystem_usage_details(output).unwrap();
        assert!(usage.metadata_profiles.is_empty());
        assert_eq!(usage.deletion_risk(), SpaceRisk::High);
        let error = ensure_usage_allows_create(Path::new("/mnt/test"), &usage)
            .expect_err("unreadable usage must refuse creation");
        let message = format!("{error:#}");
        assert!(message.contains("backend usage at /mnt/test is unreadable"));
        assert!(message.contains("btrfs filesystem usage -b /mnt/test"));
        assert!(!message.contains("at/above"));
    }

    #[test]
    fn metadata_profile_at_threshold_is_high_risk() {
        let output = r#"Overall:
    Device size:                 1000
    Used:                         500
Metadata,DUP: Size: 1000, Used: 950
"#;
        let usage = parse_filesystem_usage_details(output).unwrap();
        assert_eq!(usage.deletion_risk(), SpaceRisk::High);
        let error = ensure_usage_allows_create(Path::new("/mnt/test"), &usage)
            .expect_err("high usage must refuse creation");
        let message = format!("{error:#}");
        assert!(message.contains("data or metadata usage is at/above 95%"));
        assert!(!message.contains("unreadable"));
    }

    #[test]
    fn mixed_data_metadata_profile_is_included_in_risk() {
        let output = r#"Overall:
    Device size:                      1000
    Used:                              500
Data+Metadata,single: Size: 2000, Used: 1900
"#;
        let usage = parse_filesystem_usage_details(output).unwrap();
        assert_eq!(usage.metadata_profiles, vec![(2000, 1900)]);
        assert_eq!(usage.deletion_risk(), SpaceRisk::High);
    }

    #[test]
    fn malformed_or_zero_size_metadata_fails_closed() {
        for profile in [
            "Metadata,DUP: Size: invalid, Used: 10",
            "Metadata,DUP: Size: 0, Used: 0",
        ] {
            let output = format!(
                "Overall:\n    Device size: 1000\n    Used: 500\n{}\n",
                profile
            );
            let usage = parse_filesystem_usage_details(&output).unwrap();
            assert!(usage.malformed_metadata_profile, "profile: {}", profile);
            assert_eq!(
                usage.deletion_risk(),
                SpaceRisk::High,
                "profile: {}",
                profile
            );
        }
    }

    #[test]
    fn malformed_overall_usage_fails_closed() {
        for output in [
            "Overall:\n    Device size: 1000\n",
            "Overall:\n    Device size: 1000\n    Used: 100\n    Free (estimated): invalid\n",
            "Overall:\n    Device size: 1000\n    Used: 100\n    Free (estimated): 900 (min: invalid)\n",
        ] {
            let usage = parse_filesystem_usage_details(output).unwrap();
            assert!(usage.malformed_usage, "output: {}", output);
            assert_eq!(usage.deletion_risk(), SpaceRisk::High, "output: {}", output);
        }
    }

    #[test]
    fn deletion_risk_uses_conservative_free_estimated_minimum() {
        let output = r#"Overall:
    Device size:                 1000
    Used:                         100
    Free (estimated):             100      (min: 40)
"#;
        let usage = parse_filesystem_usage_details(output).unwrap();
        assert_eq!((usage.total, usage.used), (1000, 900));
        assert_eq!(usage.deletion_used, 960);
        assert_eq!(usage.deletion_risk(), SpaceRisk::High);
    }

    #[test]
    fn parse_btrfs_diff_output_unknown_ops_are_skipped() {
        let output = "mkfile  new.txt\nutimes  foo.txt\nxattr  bar.txt\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 1);
        assert_eq!(entries[0].change_type, ChangeType::Added);
    }

    #[test]
    fn parse_btrfs_diff_output_clone_marks_destination_modified() {
        // A same-size `cp --reflink` over an existing file emits only `clone`
        // (no update_extent or truncate) for the rewritten data.
        let output = "snapshot ./snap uuid=abc transid=2\n\
                      clone ./snap/data.bin offset=0 len=4096 from=./snap/source.bin clone_offset=0\n\
                      utimes ./snap/data.bin atime=2026-12-08T00:00:00+0000\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 1, "entries: {entries:?}");
        assert_eq!(entries[0].path, "data.bin");
        assert_eq!(entries[0].change_type, ChangeType::Modified);
    }

    #[test]
    fn parse_btrfs_diff_output_reports_metadata_and_special_files() {
        // Captured from Linux 6.12 + btrfs-progs 6.14 `btrfs send --no-data -p
        // s1 s2 | btrfs receive --dump` after chmod/chown/setfattr-only
        // changes, one content change and a new FIFO (utimes columns trimmed).
        let output = "\
snapshot        ./s2                            uuid=9a7111a2-c9f3-7b42-8614-87cb26e2a519 transid=11 parent_uuid=acca6b17-8735-454e-b248-60d5d0edbd5c parent_transid=9
chmod           ./s2/run.sh                     mode=755
utimes          ./s2/run.sh                     atime=2026-12-10T03:28:52+0000
chmod           ./s2/cred.txt                   mode=666
utimes          ./s2/cred.txt                   atime=2026-12-10T03:28:52+0000
chown           ./s2/owned.txt                  gid=1000 uid=1000
utimes          ./s2/owned.txt                  atime=2026-12-10T03:28:52+0000
chmod           ./s2/tool                       mode=4755
utimes          ./s2/tool                       atime=2026-12-10T03:28:52+0000
set_xattr       ./s2/attr.txt                   name=user.k v len=1
utimes          ./s2/attr.txt                   atime=2026-12-10T03:28:52+0000
update_extent   ./s2/content.txt                offset=0 len=4
utimes          ./s2/content.txt                atime=2026-12-10T03:28:52+0000
chmod           ./s2/keepdir                    mode=700
utimes          ./s2/keepdir                    atime=2026-12-10T03:28:52+0000
mkfifo          ./s2/o264-11-0
rename          ./s2/o264-11-0                  dest=./s2/pipe1
chown           ./s2/pipe1                      gid=0 uid=0
chmod           ./s2/pipe1                      mode=644
utimes          ./s2/pipe1                      atime=2026-12-10T03:28:52+0000
remove_xattr    ./s2/run.sh                     name=user.gone
utimes          ./s2/                           atime=2026-12-10T03:28:52+0000
";
        let entries = parse_btrfs_diff_output(output).unwrap();
        let got: Vec<(&str, &ChangeType, Option<&str>)> = entries
            .iter()
            .map(|e| (e.path.as_str(), &e.change_type, e.detail.as_deref()))
            .collect();
        assert_eq!(
            got,
            vec![
                ("run.sh", &ChangeType::Modified, Some("metadata")),
                ("cred.txt", &ChangeType::Modified, Some("metadata")),
                ("owned.txt", &ChangeType::Modified, Some("metadata")),
                ("tool", &ChangeType::Modified, Some("metadata")),
                ("attr.txt", &ChangeType::Modified, Some("metadata")),
                ("content.txt", &ChangeType::Modified, None),
                ("keepdir", &ChangeType::Modified, Some("metadata")),
                ("pipe1", &ChangeType::Added, Some("special file")),
            ]
        );
    }

    #[test]
    fn parse_btrfs_diff_output_new_file_metadata_stays_added() {
        let output = "\
snapshot        ./s2                            uuid=a transid=2 parent_uuid=b parent_transid=1
mkfile          ./s2/o257-2-0
rename          ./s2/o257-2-0                   dest=./s2/new.sh
update_extent   ./s2/new.sh                     offset=0 len=4
chown           ./s2/new.sh                     gid=0 uid=0
chmod           ./s2/new.sh                     mode=755
utimes          ./s2/new.sh                     atime=2026-12-10T03:28:52+0000
mksock          ./s2/o258-2-0
rename          ./s2/o258-2-0                   dest=./s2/agent.sock
mknod           ./s2/o259-2-0                   mode=20644 dev=0x103
rename          ./s2/o259-2-0                   dest=./s2/dev0
";
        let entries = parse_btrfs_diff_output(output).unwrap();
        let got: Vec<(&str, &ChangeType, Option<&str>)> = entries
            .iter()
            .map(|e| (e.path.as_str(), &e.change_type, e.detail.as_deref()))
            .collect();
        assert_eq!(
            got,
            vec![
                ("new.sh", &ChangeType::Added, None),
                ("agent.sock", &ChangeType::Added, Some("special file")),
                ("dev0", &ChangeType::Added, Some("special file")),
            ]
        );
    }

    #[test]
    fn parse_btrfs_diff_output_content_change_clears_xattr_metadata() {
        // btrfs send emits xattr items (key type 24) before extent items
        // (108) of the same inode. Real dump (Linux 6.6.102, btrfs-progs
        // 6.1.2) of `setfattr -n user.k -v v` plus an append, then the same
        // order for truncate and reflink clone.
        let output = "\
snapshot        ./s2                            uuid=a transid=2 parent_uuid=b parent_transid=1
set_xattr       ./s2/xattr_content.txt          name=user.k data=v len=1
update_extent   ./s2/xattr_content.txt          offset=0 len=6
utimes          ./s2/xattr_content.txt          atime=2026-12-10T03:28:52+0000
set_xattr       ./s2/acl.txt                    name=system.posix_acl_access data=x len=1
truncate        ./s2/acl.txt                    size=0
remove_xattr    ./s2/label.txt                  name=user.gone
clone           ./s2/label.txt                  offset=0 len=4 from=./s2/src.txt clone_offset=0
write           ./s2/w.txt                      offset=0 len=1
set_xattr       ./s2/w.txt                      name=user.k data=v len=1
set_xattr       ./s2/only_attr.txt              name=user.k data=v len=1
";
        let entries = parse_btrfs_diff_output(output).unwrap();
        let got: Vec<(&str, &ChangeType, Option<&str>)> = entries
            .iter()
            .map(|e| (e.path.as_str(), &e.change_type, e.detail.as_deref()))
            .collect();
        assert_eq!(
            got,
            vec![
                ("xattr_content.txt", &ChangeType::Modified, None),
                ("acl.txt", &ChangeType::Modified, None),
                ("label.txt", &ChangeType::Modified, None),
                ("w.txt", &ChangeType::Modified, None),
                ("only_attr.txt", &ChangeType::Modified, Some("metadata")),
            ]
        );
    }

    #[test]
    fn parse_btrfs_diff_capability_resend_dropped_when_unchanged() {
        // Real dump: `capbin` already had cap_net_bind_service+ep in the
        // parent snapshot; the only action afterwards was `cat capbin
        // plain.txt`. The kernel re-sends security.capability anyway.
        let output = "\
snapshot        ./s3                            uuid=a transid=3 parent_uuid=b parent_transid=2
set_xattr       ./s3/capbin                     name=security.capability data=\x01 len=20
utimes          ./s3/capbin                     atime=2026-12-10T03:28:52+0000
utimes          ./s3/plain.txt                  atime=2026-12-10T03:28:52+0000
";
        let parsed = parse_btrfs_diff_output_detailed(output).unwrap();
        assert_eq!(parsed.capability_only, vec!["capbin".to_string()]);

        let entries = drop_unchanged_capability_entries(parsed, |path| {
            assert_eq!(path, "capbin");
            true
        });
        assert!(entries.is_empty(), "{entries:?}");

        // A real `setcap` yields the same lines; when the values differ
        // the entry stays.
        let parsed = parse_btrfs_diff_output_detailed(output).unwrap();
        let entries = drop_unchanged_capability_entries(parsed, |_| false);
        let got: Vec<(&str, &ChangeType, Option<&str>)> = entries
            .iter()
            .map(|e| (e.path.as_str(), &e.change_type, e.detail.as_deref()))
            .collect();
        assert_eq!(
            got,
            vec![("capbin", &ChangeType::Modified, Some("metadata"))]
        );
    }

    #[test]
    fn parse_btrfs_diff_capability_with_other_evidence_is_not_checked() {
        let output = "\
snapshot        ./s3                            uuid=a transid=3 parent_uuid=b parent_transid=2
set_xattr       ./s3/cap_chmod                  name=security.capability data=\x01 len=20
chmod           ./s3/cap_chmod                  mode=4755
set_xattr       ./s3/cap_content                name=security.capability data=\x01 len=20
update_extent   ./s3/cap_content                offset=0 len=4
set_xattr       ./s3/cap_user                   name=security.capability data=\x01 len=20
set_xattr       ./s3/cap_user                   name=user.k data=v len=1
set_xattr       ./s3/user_only                  name=user.k data=v len=1
set_xattr       ./s3/name=security.capability   name=user.k data=v len=1
mkfile          ./s3/o260-3-0
rename          ./s3/o260-3-0                   dest=./s3/newcap
set_xattr       ./s3/newcap                     name=security.capability data=\x01 len=20
";
        let parsed = parse_btrfs_diff_output_detailed(output).unwrap();
        assert!(
            parsed.capability_only.is_empty(),
            "{:?}",
            parsed.capability_only
        );
        let entries = drop_unchanged_capability_entries(parsed, |path| panic!("checked {path}"));
        assert_eq!(entries.len(), 6);
    }

    #[test]
    fn capability_xattr_missing_or_unreadable_keeps_entry() {
        let dir = std::env::temp_dir().join(format!(
            "ws-ckpt-cap-test-{}-{}",
            std::process::id(),
            line!()
        ));
        let from = dir.join("from");
        let to = dir.join("to");
        std::fs::create_dir_all(&from).unwrap();
        std::fs::create_dir_all(&to).unwrap();
        std::fs::write(from.join("f"), b"x").unwrap();
        std::fs::write(to.join("f"), b"x").unwrap();

        assert_eq!(read_capability_xattr(&from.join("f")).unwrap(), None);
        // Absent in both snapshots: unchanged.
        assert!(capability_xattr_unchanged(&from, &to, "f"));
        // Unreadable on one side: keep the entry.
        assert!(read_capability_xattr(&to.join("missing")).is_err());
        assert!(!capability_xattr_unchanged(&from, &to, "missing"));

        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn parse_btrfs_diff_output_clone_into_new_file_stays_added() {
        let output = "snapshot ./snap uuid=abc transid=2\n\
                      mkfile ./snap/o258-7-0\n\
                      rename ./snap/o258-7-0 dest=./snap/copy.bin\n\
                      clone ./snap/o258-7-0 offset=0 len=4096 from=./snap/source.bin clone_offset=0\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 1, "entries: {entries:?}");
        assert_eq!(entries[0].path, "copy.bin");
        assert_eq!(entries[0].change_type, ChangeType::Added);
    }

    // mkfile temp + rename temp→foo.txt + update_extent foo.txt → Added wins.
    #[test]
    fn parse_btrfs_diff_output_added_file_with_temp_rename() {
        let output = "snapshot  ./snap_a_ro  uuid=abc transid=1\n\
                      mkfile          ./snap_a_ro/o257-34321-0\n\
                      rename          ./snap_a_ro/o257-34321-0  dest=./snap_a_ro/foo.txt\n\
                      update_extent   ./snap_a_ro/foo.txt  offset=0 len=6\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 1, "entries: {:?}", entries);
        assert_eq!(entries[0].path, "foo.txt");
        assert_eq!(entries[0].change_type, ChangeType::Added);
    }

    // symlink temp + rename temp→mylink → Added(mylink, "symlink").
    #[test]
    fn parse_btrfs_diff_output_symlink_with_temp_rename() {
        let output = "snapshot  ./snap_a_ro  uuid=abc transid=1\n\
                      symlink         ./snap_a_ro/o258-34321-0  dest=/etc/passwd\n\
                      rename          ./snap_a_ro/o258-34321-0  dest=./snap_a_ro/mylink\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 1, "entries: {:?}", entries);
        assert_eq!(entries[0].path, "mylink");
        assert_eq!(entries[0].change_type, ChangeType::Added);
        assert_eq!(entries[0].detail.as_deref(), Some("symlink"));
    }

    // link new dest=existing where existing is NOT unlinked → real hardlink.
    #[test]
    fn parse_btrfs_diff_output_real_hardlink_emits_added() {
        let output = "snapshot  ./snap_a_ro  uuid=abc transid=1\n\
                      mkfile          ./snap_a_ro/o259-34321-0\n\
                      rename          ./snap_a_ro/o259-34321-0  dest=./snap_a_ro/target.txt\n\
                      link            ./snap_a_ro/hardlink_to_target  dest=target.txt\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 2, "entries: {:?}", entries);
        assert_eq!(entries[0].path, "target.txt");
        assert_eq!(entries[0].change_type, ChangeType::Added);
        assert_eq!(entries[1].path, "hardlink_to_target");
        assert_eq!(entries[1].change_type, ChangeType::Added);
        assert_eq!(entries[1].detail.as_deref(), Some("hardlink"));
    }

    // mv foo.txt → bar.txt: link bar dest=foo + unlink foo → single Renamed,
    // Deleted(foo) suppressed.
    #[test]
    fn parse_btrfs_diff_output_mv_emits_renamed_and_drops_deleted() {
        let output = "snapshot  ./snap_b_ro  uuid=abc transid=2\n\
                      link            ./snap_b_ro/bar.txt  dest=foo.txt\n\
                      unlink          ./snap_b_ro/foo.txt\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 1, "entries: {:?}", entries);
        assert_eq!(entries[0].path, "bar.txt");
        assert_eq!(entries[0].change_type, ChangeType::Renamed);
        assert_eq!(entries[0].detail.as_deref(), Some("foo.txt → bar.txt"));
    }

    // rmdir foo + mkfile foo: Added wins over Deleted, and the old "directory"
    // detail must NOT leak into the new file entry.
    #[test]
    fn parse_btrfs_diff_output_replace_clears_stale_detail() {
        let output = "snapshot  ./snap  uuid=abc transid=1\n\
                      rmdir   ./snap/foo\n\
                      mkfile  ./snap/o100-1-0\n\
                      rename  ./snap/o100-1-0  dest=./snap/foo\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 1, "entries: {:?}", entries);
        assert_eq!(entries[0].path, "foo");
        assert_eq!(entries[0].change_type, ChangeType::Added);
        assert_eq!(entries[0].detail, None, "stale 'directory' detail leaked");
    }

    // Two `link X dest=foo` plus one `unlink foo`: only the first link is
    // treated as the mv rename; the second is a real hardlink Added.
    #[test]
    fn parse_btrfs_diff_output_multi_link_to_same_old_path() {
        let output = "snapshot  ./snap  uuid=abc transid=1\n\
                      link    ./snap/bar  dest=foo\n\
                      link    ./snap/baz  dest=foo\n\
                      unlink  ./snap/foo\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 2, "entries: {:?}", entries);
        assert_eq!(entries[0].path, "bar");
        assert_eq!(entries[0].change_type, ChangeType::Renamed);
        assert_eq!(entries[0].detail.as_deref(), Some("foo → bar"));
        assert_eq!(entries[1].path, "baz");
        assert_eq!(entries[1].change_type, ChangeType::Added);
        assert_eq!(entries[1].detail.as_deref(), Some("hardlink"));
    }

    // PB-004: update_extent before mkfile (both resolve to same real path);
    // Added must win over the earlier-seen Modified via precedence dedup.
    #[test]
    fn parse_btrfs_diff_output_added_wins_over_modified_when_extent_first() {
        let output = "snapshot  ./snap  uuid=abc transid=1\n\
                      update_extent   ./snap/foo.txt  offset=0 len=6\n\
                      mkfile          ./snap/o100-1-0\n\
                      rename          ./snap/o100-1-0  dest=./snap/foo.txt\n";
        let entries = parse_btrfs_diff_output(output).unwrap();
        assert_eq!(entries.len(), 1, "entries: {:?}", entries);
        assert_eq!(entries[0].path, "foo.txt");
        assert_eq!(entries[0].change_type, ChangeType::Added);
    }

    #[test]
    fn parse_filesystem_usage_approx_variant() {
        let output = r#"Overall:
    Device size (approx):        107374182400
    Device allocated:             10737418240
    Device unallocated:           96636764160
    Used (approx):                 5368709120
"#;
        let (total, used) = parse_filesystem_usage(output).unwrap();
        assert_eq!(total, 107374182400);
        assert_eq!(used, 5368709120);
    }

    #[test]
    fn extract_numeric_after_marker_picks_correct_value() {
        assert_eq!(
            extract_numeric_after_marker(
                "Free (estimated):  52593926144      (min: 26833035264)",
                "Free (estimated):"
            ),
            Some(52593926144)
        );
        assert_eq!(
            extract_numeric_after_marker("Free (estimated):  12345", "Free (estimated):"),
            Some(12345)
        );
        assert_eq!(
            extract_numeric_after_marker("no matching field here", "Free (estimated):"),
            None
        );
    }

    // -------------------------------------------------------------------------
    // Tests for recover_orphan_backup
    // -------------------------------------------------------------------------

    /// No orphan backup → noop. Does not touch original_path or subvol_path.
    #[tokio::test]
    async fn recover_orphan_backup_noop_when_no_backup() {
        let tmp = tempfile::tempdir().unwrap();
        let orig = tmp.path().join("ws");
        let subvol = tmp.path().join("subvol");
        tokio::fs::create_dir(&orig).await.unwrap();
        tokio::fs::write(orig.join("user.txt"), b"keep")
            .await
            .unwrap();

        recover_orphan_backup(orig.to_str().unwrap(), &subvol, None)
            .await
            .unwrap();

        assert!(orig.join("user.txt").exists(), "original untouched");
        assert!(!subvol.exists(), "subvol untouched");
        assert!(
            !tmp.path().join("ws.pre-init-bak").exists(),
            "no backup created"
        );
    }

    /// Orphan backup + no subvol → restores backup to original_path. (Case 1)
    #[tokio::test]
    async fn recover_orphan_backup_restores_user_data_when_no_subvol() {
        let tmp = tempfile::tempdir().unwrap();
        let orig = tmp.path().join("ws");
        let bak = tmp.path().join("ws.pre-init-bak");
        let subvol = tmp.path().join("subvol");

        tokio::fs::create_dir(&bak).await.unwrap();
        tokio::fs::write(bak.join("foo.txt"), b"important")
            .await
            .unwrap();

        recover_orphan_backup(orig.to_str().unwrap(), &subvol, None)
            .await
            .unwrap();

        assert!(!bak.exists(), "backup consumed by rename");
        assert!(orig.is_dir(), "original restored as real dir");
        assert!(orig.join("foo.txt").exists(), "user data restored");
    }

    /// Orphan backup + no subvol + stale empty dir at original → removes the
    /// stale dir and restores backup. (Case 1 with fixture-like state.)
    #[tokio::test]
    async fn recover_orphan_backup_clears_stale_empty_dir_at_original() {
        let tmp = tempfile::tempdir().unwrap();
        let orig = tmp.path().join("ws");
        let bak = tmp.path().join("ws.pre-init-bak");
        let subvol = tmp.path().join("subvol");

        tokio::fs::create_dir(&bak).await.unwrap();
        tokio::fs::write(bak.join("foo.txt"), b"keep")
            .await
            .unwrap();
        // Simulate a test fixture's `rm -rf + mkdir -p` leaving an empty dir.
        tokio::fs::create_dir(&orig).await.unwrap();

        recover_orphan_backup(orig.to_str().unwrap(), &subvol, None)
            .await
            .unwrap();

        assert!(!bak.exists());
        assert!(
            orig.join("foo.txt").exists(),
            "user data restored over empty dir"
        );
    }

    /// Orphan backup + no subvol + stale dangling symlink at original → removes
    /// the symlink and restores backup. (Case 1 with broken symlink.)
    #[tokio::test]
    async fn recover_orphan_backup_clears_dangling_symlink_at_original() {
        let tmp = tempfile::tempdir().unwrap();
        let orig = tmp.path().join("ws");
        let bak = tmp.path().join("ws.pre-init-bak");
        let subvol = tmp.path().join("subvol");
        let ghost = tmp.path().join("nonexistent-target");

        tokio::fs::create_dir(&bak).await.unwrap();
        tokio::fs::write(bak.join("foo.txt"), b"keep")
            .await
            .unwrap();
        tokio::fs::symlink(&ghost, &orig).await.unwrap(); // dangling symlink

        recover_orphan_backup(orig.to_str().unwrap(), &subvol, None)
            .await
            .unwrap();

        assert!(!bak.exists());
        assert!(orig.is_dir(), "original is real dir, not symlink");
        assert!(orig.join("foo.txt").exists());
    }

    /// Orphan backup + non-empty dir at original → refuses and preserves user
    /// data in both locations. (Case 1 safety bail.)
    #[tokio::test]
    async fn recover_orphan_backup_refuses_non_empty_dir_at_original() {
        let tmp = tempfile::tempdir().unwrap();
        let orig = tmp.path().join("ws");
        let bak = tmp.path().join("ws.pre-init-bak");
        let subvol = tmp.path().join("subvol");

        tokio::fs::create_dir(&bak).await.unwrap();
        tokio::fs::write(bak.join("from_backup.txt"), b"keep")
            .await
            .unwrap();
        tokio::fs::create_dir(&orig).await.unwrap();
        tokio::fs::write(orig.join("racer.txt"), b"foreign")
            .await
            .unwrap();

        let err = recover_orphan_backup(orig.to_str().unwrap(), &subvol, None)
            .await
            .unwrap_err();
        let msg = format!("{:#}", err);
        assert!(msg.contains("non-empty directory"), "got: {}", msg);
        assert!(msg.contains("remove"), "actionable error: {}", msg);

        // Both must be preserved — no data loss.
        assert!(bak.join("from_backup.txt").exists());
        assert!(orig.join("racer.txt").exists());
    }

    /// Orphan backup + subvol exists → bails with actionable error pointing
    /// at `ws-ckpt recover`. Does not touch either path. (Case 2.)
    #[tokio::test]
    async fn recover_orphan_backup_bails_when_subvol_exists() {
        let tmp = tempfile::tempdir().unwrap();
        let orig = tmp.path().join("ws");
        let bak = tmp.path().join("ws.pre-init-bak");
        let subvol = tmp.path().join("subvol");

        tokio::fs::create_dir(&bak).await.unwrap();
        tokio::fs::write(bak.join("user.txt"), b"keep")
            .await
            .unwrap();
        tokio::fs::create_dir(&subvol).await.unwrap();
        tokio::fs::write(subvol.join("migrated.txt"), b"partial")
            .await
            .unwrap();

        let err = recover_orphan_backup(orig.to_str().unwrap(), &subvol, None)
            .await
            .unwrap_err();
        let msg = format!("{:#}", err);
        assert!(msg.contains("ws-ckpt recover"), "actionable error: {}", msg);
        assert!(msg.contains("interrupted prior init"), "context: {}", msg);

        // Nothing should be destroyed on ambiguous state.
        assert!(bak.join("user.txt").exists());
        assert!(subvol.join("migrated.txt").exists());
    }

    // ── Zombie subvolume handling on a real filesystem (#3053) ──
    // Same environment requirements as the tests above (root + mounted btrfs
    // at /mnt/btrfs-workspace). Smoke-level: a clean small filesystem cannot
    // reliably reproduce the ENOSPC cleaner stall, so these verify the new
    // code paths execute correctly against real btrfs-progs output.

    /// Poll until the cleaner drains all deleted subvolumes (bounded).
    ///
    /// A plain async delete leaves a TRANSIENT `list -d` entry even on a
    /// healthy fs — the idle cleaner wakes on a ~30s cycle, so draining can
    /// take one or two cycles. Tests must not assert emptiness immediately
    /// (or even within a few seconds) after an unguarded delete. This is
    /// exactly the latency the guarded High-risk path removes by polling with
    /// `btrfs subvolume sync`; its caller's preceding commit kicks the cleaner.
    async fn wait_no_deleted_subvolumes(mount: &Path, attempts: u32) -> bool {
        for _ in 0..attempts {
            match list_deleted_subvolumes(mount).await {
                Ok(ids) if ids.is_empty() => return true,
                _ => {}
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        false
    }

    /// Common baseline for the real-fs tests: dead list drained AND usage
    /// back below the guard threshold. Makes the suite order-independent —
    /// a failing test cannot poison the next one's risk assessment.
    async fn wait_clean_baseline(mount: &Path) -> bool {
        if !wait_no_deleted_subvolumes(mount, 600).await {
            return false;
        }
        for _ in 0..600 {
            if assess_space_risk(mount).await == SpaceRisk::Low {
                return true;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        false
    }

    #[tokio::test]
    #[ignore = "requires root + btrfs filesystem"]
    async fn space_aware_delete_on_real_btrfs() {
        let _test_guard = lock_real_btrfs_test().await;
        let mount = PathBuf::from("/mnt/btrfs-workspace");
        let path = mount.join("test-guarded-delete");
        let _ = delete_subvolume(&path).await;
        assert!(wait_clean_baseline(&mount).await, "baseline not clean");

        create_subvolume(&path).await.expect("create_subvolume");
        // Fresh small fs → Low risk → plain delete path.
        assert_eq!(assess_space_risk(&mount).await, SpaceRisk::Low);
        delete_subvolume_space_aware(&path, &mount)
            .await
            .expect("space-aware delete failed");
        assert!(!path.exists());
        // Unguarded delete is async and the idle cleaner wakes on a ~30s
        // cycle: allow two cycles for the transient entry to drain. A healthy
        // fs must not retain zombies beyond that.
        assert!(
            wait_no_deleted_subvolumes(&mount, 600).await,
            "cleaner did not drain deleted subvolume within 60s"
        );
    }

    #[tokio::test]
    #[ignore = "requires root + btrfs filesystem"]
    async fn high_risk_delete_syncs_on_real_btrfs() {
        let _test_guard = lock_real_btrfs_test().await;
        let mount = PathBuf::from("/mnt/btrfs-workspace");
        let path = mount.join("test-highrisk-delete");
        let _ = delete_subvolume(&path).await;
        assert!(wait_clean_baseline(&mount).await, "baseline not clean");

        create_subvolume(&path).await.expect("create_subvolume");
        // Force the guarded branch: rootid capture + delete + commit kick +
        // bounded subvolume sync + visibility commit.
        delete_subvolume_with_risk(&path, &mount, SpaceRisk::High)
            .await
            .expect("guarded delete failed");
        assert!(!path.exists());
        assert!(list_deleted_subvolumes(&mount).await.unwrap().is_empty());
    }

    /// Everything the full-fs scenario measured, collected before teardown so
    /// asserts run after the dedicated filesystem is destroyed (a failing
    /// assert must never leave mounts/loops behind).
    struct FullFsOutcome {
        pct: f64,
        risk: SpaceRisk,
        victim_id: u64,
        deleted: Result<()>,
        used_before: u64,
        used_after: u64,
        zombies_at_check: Vec<u64>,
        late_drained: bool,
        used_late: u64,
        /// A fill-round dd actually failed — the fs reached the true ENOSPC
        /// edge, where a stalled cleaner is legitimate (contract branch b).
        hit_enospc: bool,
    }

    #[tokio::test]
    #[ignore = "requires root + btrfs-progs + a free loop device"]
    async fn guarded_delete_reclaims_space_on_full_fs() {
        let _test_guard = lock_real_btrfs_test().await;
        // The core #3053 guarantee, mirroring the incident sequence: with the
        // backend at the >=95% guard threshold, a guarded delete (rootid
        // capture + delete + commit-kick + bounded `btrfs subvolume sync`
        // wait + visibility commit) must actually RECLAIM, not just detect.
        // The commit kick is what starts the cleaner (`subvolume sync` only
        // polls), so when the fill stopped at its ~96% target with dd still
        // succeeding — free space remains for the cleaner's metadata — the
        // asserted contract is:
        //
        //   (a) the space is reclaimed synchronously, OR
        //   (c) the space is reclaimed within the bounded drain window.
        //
        // Merely DETECTING a stall (victim still on the dead list) does NOT
        // pass in that regime: after a proper kick, an undrained zombie means
        // the kick-before-wait ordering regressed (review P1). Detection
        // alone is only tolerated on the true-ENOSPC edge (a fill round's dd
        // actually failed), where the cleaner legitimately cannot progress
        // and the WARN-with-recovery-guidance path is the correct outcome:
        //
        //   (b) hit_enospc AND the stall is DETECTED.
        //
        // Runs on a DEDICATED 2GiB loop fs: an ENOSPC-traumatized btrfs can
        // misbehave for subsequent operations, so this test must neither
        // poison nor be poisoned by the shared /mnt/btrfs-workspace.
        //
        // The victim is created BEFORE the fill: on a full backend, rollback
        // deletes a pre-existing subvolume (the old workspace generation);
        // nothing new of substance can be written at that point.
        let img = PathBuf::from("/tmp/ws-ckpt-fullfs-test.img");
        let mnt = PathBuf::from("/mnt/ws-ckpt-fullfs-test");
        let filler = mnt.join("filler");
        let victim = mnt.join("victim");
        let img_str = img.to_string_lossy().to_string();
        let mnt_str = mnt.to_string_lossy().to_string();

        async fn sh(cmd: &str, args: &[&str]) -> Result<()> {
            let out = Command::new(cmd)
                .args(args)
                .output()
                .await
                .with_context(|| format!("spawn {cmd}"))?;
            if !out.status.success() {
                bail!(
                    "{cmd} {:?} failed: {}",
                    args,
                    String::from_utf8_lossy(&out.stderr).trim()
                );
            }
            Ok(())
        }

        let _ = tokio::fs::remove_file(&img).await;
        tokio::fs::create_dir_all(&mnt).await.expect("mkdir mnt");

        // Scenario body: everything fallible; teardown below runs regardless.
        let mut loop_dev: Option<String> = None;
        let outcome: Result<FullFsOutcome> = async {
            sh("truncate", &["-s", "2G", img_str.as_str()]).await?;
            let out = Command::new("losetup")
                .args(["--find", "--show", img_str.as_str()])
                .output()
                .await
                .context("spawn losetup")?;
            if !out.status.success() {
                bail!(
                    "losetup failed: {}",
                    String::from_utf8_lossy(&out.stderr).trim()
                );
            }
            let dev = String::from_utf8_lossy(&out.stdout).trim().to_string();
            // Register the loop device BEFORE mkfs: if mkfs fails the
            // scenario returns early, and teardown must still `losetup -d` —
            // otherwise the device stays attached to a since-deleted image
            // (leaked loop + anonymous inode pinning the space).
            loop_dev = Some(dev.clone());
            sh("mkfs.btrfs", &["-f", dev.as_str()]).await?;
            sh("mount", &[dev.as_str(), mnt_str.as_str()]).await?;

            // 1. Victim subvolume with real data.
            create_subvolume(&victim).await?;
            let victim_data = format!("of={}", victim.join("data").display());
            sh(
                "dd",
                &["if=/dev/zero", victim_data.as_str(), "bs=1M", "count=20"],
            )
            .await?;

            // 2. Fill in 64MiB rounds up to >=96%, COMMITTING each round:
            //    buffered writes hide behind delayed allocation, leaving
            //    Free (estimated) — and thus the guard decision — stale until
            //    writeback (observed empirically: uncommitted fills read ~17%
            //    while the fs was actually at ENOSPC).
            create_subvolume(&filler).await?;
            let mut pct = 0.0f64;
            let mut hit_enospc = false;
            for round in 0..40u32 {
                commit_filesystem(&mnt).await;
                let (total, used) = get_filesystem_usage(&mnt).await?;
                pct = if total > 0 {
                    used as f64 / total as f64 * 100.0
                } else {
                    0.0
                };
                if pct >= 96.0 {
                    break;
                }
                let f = filler.join(format!("f{round}"));
                let of = format!("of={}", f.display());
                let wrote = sh("dd", &["if=/dev/zero", of.as_str(), "bs=1M", "count=64"])
                    .await
                    .is_ok();
                if !wrote {
                    // True-ENOSPC edge: contract branch (b) becomes legal.
                    hit_enospc = true;
                    // Transient ENOSPC from delalloc reservations: commit and
                    // squeeze a smaller block in; a failure here means the fs
                    // is truly at the edge — usage is then past the threshold.
                    commit_filesystem(&mnt).await;
                    let _ = sh("dd", &["if=/dev/zero", of.as_str(), "bs=1M", "count=16"]).await;
                    break;
                }
            }
            commit_filesystem(&mnt).await;

            // 3. The production classifier must see High; then run the guarded
            //    delete and measure what the guard actually achieved.
            let risk = assess_space_risk(&mnt).await;
            let victim_id = get_subvolume_id(&victim).await?;
            let (_t, used_before) = get_filesystem_usage(&mnt).await?;
            let deleted = delete_subvolume_with_risk(&victim, &mnt, SpaceRisk::High).await;
            let (_t, used_after) = get_filesystem_usage(&mnt).await?;
            let zombies_at_check = list_deleted_subvolumes(&mnt).await.unwrap_or_default();

            // 4. Bounded late-drain window (contract branch c), doubling as
            //    pre-umount cleanup so the umount is not stuck dropping data.
            let late_drained = wait_no_deleted_subvolumes(&mnt, 1200).await;
            commit_filesystem(&mnt).await;
            let (_t, used_late) = get_filesystem_usage(&mnt).await?;

            let _ = delete_subvolume(&filler).await;
            let _ = wait_no_deleted_subvolumes(&mnt, 600).await;
            commit_filesystem(&mnt).await;

            Ok(FullFsOutcome {
                pct,
                risk,
                victim_id,
                deleted,
                used_before,
                used_after,
                zombies_at_check,
                late_drained,
                used_late,
                hit_enospc,
            })
        }
        .await;

        // Teardown ALWAYS runs (also on scenario error): umount (bounded —
        // btrfs umount drains pending deletes synchronously and can be slow),
        // detach the loop, drop the image. Nothing may leak into the host.
        let umounted =
            tokio::time::timeout(Duration::from_secs(300), sh("umount", &[mnt_str.as_str()]))
                .await
                .map_err(|_| anyhow::anyhow!("umount timed out"))
                .and_then(|r| r);
        if umounted.is_err() {
            let _ = sh("umount", &["-l", mnt_str.as_str()]).await;
        }
        if let Some(dev) = loop_dev {
            let _ = sh("losetup", &["-d", dev.as_str()]).await;
        }
        let _ = tokio::fs::remove_file(&img).await;
        let _ = tokio::fs::remove_dir(&mnt).await;

        let o = outcome.expect("full-fs scenario setup/execution failed");

        // Contract asserts (after teardown — failures must not leak state).
        assert_eq!(
            o.risk,
            SpaceRisk::High,
            "fill stopped at {:.1}% — expected >=95% guard regime",
            o.pct
        );
        o.deleted.expect("guarded delete on full fs failed");
        let sync_reclaimed = o.used_before.saturating_sub(o.used_after) >= 15 * 1024 * 1024
            && o.zombies_at_check.is_empty();
        let stall_detected = o.zombies_at_check.contains(&o.victim_id);
        let late_reclaimed =
            o.late_drained && o.used_before.saturating_sub(o.used_late) >= 15 * 1024 * 1024;
        if o.hit_enospc {
            // True-ENOSPC edge (a fill dd failed): the cleaner legitimately
            // cannot progress, so DETECTION — the WARN-with-recovery-guidance
            // path — is an acceptable outcome alongside actual reclaim.
            assert!(
                sync_reclaimed || stall_detected || late_reclaimed,
                "guard contract violated at {:.1}% (true ENOSPC): used {} -> {} (late {}), \
                 zombies {:?}, victim id {}, late_drained {} — space was pinned SILENTLY",
                o.pct,
                o.used_before,
                o.used_after,
                o.used_late,
                o.zombies_at_check,
                o.victim_id,
                o.late_drained
            );
        } else {
            // Fill stopped at its target with dd still succeeding: the guard
            // kicked the cleaner via commit BEFORE waiting, so the drop must
            // complete within the bounded windows. A stall_detected-only
            // outcome here means the kick-before-wait ordering regressed —
            // a wait-only sync never starts a stalled cleaner (review P1).
            assert!(
                sync_reclaimed || late_reclaimed,
                "guard failed to RECLAIM at {:.1}% (no true ENOSPC): used {} -> {} (late {}), \
                 zombies {:?}, victim id {}, late_drained {} — cleaner was kicked but the drop \
                 never drained; kick-before-wait ordering regressed?",
                o.pct,
                o.used_before,
                o.used_after,
                o.used_late,
                o.zombies_at_check,
                o.victim_id,
                o.late_drained
            );
        }
    }

    #[tokio::test]
    #[ignore = "requires root + btrfs filesystem"]
    async fn zombie_sweep_noop_on_clean_fs() {
        let _test_guard = lock_real_btrfs_test().await;
        let mount = PathBuf::from("/mnt/btrfs-workspace");
        // Earlier tests' async deletes may still be draining on the cleaner's
        // ~30s cycle; establish a clean baseline before exercising the sweep.
        assert!(wait_clean_baseline(&mount).await, "baseline not clean");
        // Clean fs → sweep must return immediately without errors/panics
        // (both policies short-circuit on an empty dead list).
        sweep_zombie_subvolumes(
            &mount,
            ZombieSweepPolicy::KickThenWait {
                wait_timeout: Duration::from_secs(5),
            },
        )
        .await;
        sweep_zombie_subvolumes(&mount, ZombieSweepPolicy::KickOnly).await;
        assert!(list_deleted_subvolumes(&mount).await.unwrap().is_empty());
    }

    // ── Zombie subvolume parsing & space-risk decision (#3053) ──
    // Pure functions; no root/btrfs required.

    #[test]
    fn parse_deleted_subvolume_ids_real_progs_output() {
        // Without `-a`, btrfs-progs prints unresolved paths as bare DELETED.
        // A true deleted root has top level 0; a live subvolume whose ancestor
        // was deleted retains a non-zero top level and must never enter sync.
        let output = "\
ID 259 gen 40 top level 0 path DELETED
ID 262 gen 43 top level 256 path DELETED
ID 263 gen 44 top level 0 path DELETED
";
        assert_eq!(parse_deleted_subvolume_ids(output).unwrap(), vec![259, 263]);
    }

    #[test]
    fn parse_deleted_subvolume_ids_filters_live_entries_defensively() {
        // `list -d` never emits normal live entries (only_deleted filtering),
        // but the parser stays robust if fed an unfiltered `list` output.
        let output = "\
ID 256 gen 34 top level 5 path <FS_TREE>/ws-ckpt-data
ID 259 gen 40 top level 0 path DELETED
ID 260 gen 41 top level 256 path <FS_TREE>/snapshots/ws-abc/snap-1
";
        assert_eq!(parse_deleted_subvolume_ids(output).unwrap(), vec![259]);
    }

    #[test]
    fn parse_deleted_subvolume_ids_rejects_malformed_nonempty_output() {
        assert!(parse_deleted_subvolume_ids("").unwrap().is_empty());
        for output in [
            "garbage line\n",
            "ID notanumber top level 0 path DELETED\n",
            "ID 259 gen 40 path DELETED\n",
        ] {
            assert!(parse_deleted_subvolume_ids(output).is_err(), "{output:?}");
        }
    }

    #[test]
    fn parse_deleted_subvolume_ids_excludes_live_orphans() {
        let bare = "ID 300 gen 55 top level 256 path DELETED\n";
        assert!(parse_deleted_subvolume_ids(bare).unwrap().is_empty());

        // `-a` is not used, but prefixed output remains harmless if supplied.
        let prefixed = "ID 301 gen 56 top level 256 path <FS_TREE>/DELETED\n";
        assert!(parse_deleted_subvolume_ids(prefixed).unwrap().is_empty());
    }

    #[test]
    fn space_risk_threshold_boundary() {
        let total = 1000;
        // Just below the 95% threshold → Low.
        assert_eq!(space_risk_from_usage(total, 949), SpaceRisk::Low);
        // Exactly at the threshold → High.
        assert_eq!(space_risk_from_usage(total, 950), SpaceRisk::High);
        // Above → High (including the fully-pinned ENOSPC case).
        assert_eq!(space_risk_from_usage(total, 1000), SpaceRisk::High);
    }

    #[test]
    fn space_risk_unknown_capacity_fails_closed() {
        // total==0 means the capacity is UNKNOWN (unreadable/unparsable
        // usage output). Unknown must fail CLOSED (review P1-2): the
        // degraded-probe regime is where ENOSPC zombies breed, and the
        // guarded path can never turn a working delete into a failing one.
        assert_eq!(space_risk_from_usage(0, 0), SpaceRisk::High);
        assert_eq!(space_risk_from_usage(0, 100), SpaceRisk::High);
    }

    #[test]
    fn unparsable_usage_output_fails_closed() {
        // Localized/garbled `btrfs filesystem usage` output degrades to
        // total=0 in the parser — which the classifier must treat as High.
        let (total, used) = parse_filesystem_usage("vollig unerwartete Ausgabe\n").unwrap();
        assert_eq!(total, 0);
        assert_eq!(space_risk_from_usage(total, used), SpaceRisk::High);
    }

    // ── Mount point resolution for recovery guidance (#3053) ──

    #[test]
    fn mount_points_longest_prefix_wins() {
        let mounts = "\
proc /proc proc rw 0 0
/dev/sda1 / ext4 rw 0 0
/dev/loop0 /mnt/btrfs btrfs rw,relatime 0 0
";
        // btrfs-base: data_root is a subdirectory of the real mount.
        assert_eq!(
            mount_points_for_device_in(mounts, Path::new("/mnt/btrfs/ws-ckpt-data")),
            vec![PathBuf::from("/mnt/btrfs")]
        );
        // Exact mount point resolves to itself (btrfs-loop case).
        assert_eq!(
            mount_points_for_device_in(mounts, Path::new("/mnt/btrfs")),
            vec![PathBuf::from("/mnt/btrfs")]
        );
        // Falls back to the root fs for paths outside the btrfs mount.
        assert_eq!(
            mount_points_for_device_in(mounts, Path::new("/var/lib/ws-ckpt")),
            vec![PathBuf::from("/")]
        );
    }

    #[test]
    fn mount_points_collects_whole_device() {
        // Review P2: the same btrfs device mounted at several points (another
        // subvolume, a bind mount) — ALL of them must be reported, because
        // the cleaner only resets when the LAST mount goes away.
        let mounts = "\
/dev/loop0 /mnt/btrfs btrfs rw,relatime 0 0
/dev/loop0 /mnt/btrfs-alt btrfs rw,subvol=other 0 0
/dev/loop0 /opt/bind btrfs rw 0 0
/dev/sda1 / ext4 rw 0 0
";
        assert_eq!(
            mount_points_for_device_in(mounts, Path::new("/mnt/btrfs/ws-ckpt-data")),
            vec![
                PathBuf::from("/mnt/btrfs"),
                PathBuf::from("/mnt/btrfs-alt"),
                PathBuf::from("/opt/bind"),
            ]
        );
        // A path under the OTHER subvolume mount resolves to the same device set.
        assert_eq!(
            mount_points_for_device_in(mounts, Path::new("/opt/bind/x")).len(),
            3
        );
        // A different device contributes nothing.
        assert_eq!(
            mount_points_for_device_in(mounts, Path::new("/etc/hosts")),
            vec![PathBuf::from("/")]
        );
    }

    #[test]
    fn mount_points_no_sibling_prefix_confusion() {
        // "/mnt/btrfs2" must not be treated as containing "/mnt/btrfs2x/...".
        let mounts = "/dev/loop0 /mnt/btrfs2 btrfs rw 0 0\n";
        assert!(mount_points_for_device_in(mounts, Path::new("/mnt/btrfs2x/data")).is_empty());
    }

    #[test]
    fn mount_points_decodes_octal_escapes() {
        // Spaces in mount points are octal-escaped in /proc/mounts.
        let mounts = "/dev/loop0 /mnt/my\\040disk btrfs rw 0 0\n";
        assert_eq!(
            mount_points_for_device_in(mounts, Path::new("/mnt/my disk/ws-ckpt-data")),
            vec![PathBuf::from("/mnt/my disk")]
        );
    }

    #[test]
    fn mount_points_garbage_lines_skipped() {
        assert!(mount_points_for_device_in("", Path::new("/a")).is_empty());
        assert!(mount_points_for_device_in("oneword\n", Path::new("/a")).is_empty());
    }

    #[test]
    fn mount_points_stacked_root_prefers_effective_mount() {
        let mounts = "\
rootfs / rootfs rw 0 0
/dev/vda1 / btrfs rw,relatime 0 0
/dev/vda1 /var/lib/ws-ckpt btrfs rw,relatime 0 0
";
        assert_eq!(
            mount_points_for_device_in(mounts, Path::new("/etc/hosts")),
            vec![PathBuf::from("/"), PathBuf::from("/var/lib/ws-ckpt")]
        );
    }

    #[test]
    fn mount_points_stacked_mount_ignores_obscured_device() {
        let mounts = "\
/dev/loop0 /mnt/btrfs btrfs rw,relatime 0 0
/dev/loop0 /mnt/btrfs-alt btrfs rw,subvol=other 0 0
/dev/loop1 /mnt/btrfs btrfs rw,relatime 0 0
";
        // Topmost mount at /mnt/btrfs is /dev/loop1, not buried /dev/loop0.
        assert_eq!(
            mount_points_for_device_in(mounts, Path::new("/mnt/btrfs/ws-ckpt-data")),
            vec![PathBuf::from("/mnt/btrfs")]
        );
        // Active mount of /dev/loop0 is only /mnt/btrfs-alt; obscured /mnt/btrfs is excluded.
        assert_eq!(
            mount_points_for_device_in(mounts, Path::new("/mnt/btrfs-alt/ws-ckpt-data")),
            vec![PathBuf::from("/mnt/btrfs-alt")]
        );
    }

    #[test]
    fn mount_points_root_and_prefix_edge_cases() {
        let mounts = "\
/dev/sda1 / ext4 rw 0 0
/dev/loop0 /mnt/ws btrfs rw 0 0
";
        assert_eq!(
            mount_points_for_device_in(mounts, Path::new("/mnt/ws2/data")),
            vec![PathBuf::from("/")]
        );
        assert_eq!(
            mount_points_for_device_in(mounts, Path::new("/a")),
            vec![PathBuf::from("/")]
        );
        assert_eq!(
            mount_points_for_device_in(mounts, Path::new("/")),
            vec![PathBuf::from("/")]
        );
        assert_eq!(
            mount_points_for_device_in(mounts, Path::new("/mnt/ws/")),
            vec![PathBuf::from("/mnt/ws")]
        );
    }

    // ── Recovery guidance phrasing (#3053 review P1-a / P2) ──

    #[test]
    fn recovery_guidance_single_mount_names_real_mount_point() {
        let text = recovery_guidance_text(
            &[PathBuf::from("/mnt/btrfs")],
            Path::new("/mnt/btrfs/ws-ckpt-data"),
        );
        assert!(text.contains("stop ws-ckpt"), "{}", text);
        assert!(text.contains("umount \"/mnt/btrfs\""), "{}", text);
        assert!(
            text.contains("containing \"/mnt/btrfs/ws-ckpt-data\""),
            "{}",
            text
        );
    }

    #[test]
    fn recovery_guidance_multi_mount_requires_umount_all() {
        // Review P2: naming ONE mount point of a multi-mount device would
        // leave the superblock alive and the cleaner un-reset — the guidance
        // must list every mount point.
        let text = recovery_guidance_text(
            &[PathBuf::from("/mnt/btrfs"), PathBuf::from("/mnt/btrfs-alt")],
            Path::new("/mnt/btrfs/ws-ckpt-data"),
        );
        assert!(text.contains("umount ALL of"), "{}", text);
        assert!(text.contains("/mnt/btrfs-alt"), "{}", text);
        assert!(text.contains("LAST mount"), "{}", text);
    }

    #[test]
    fn recovery_guidance_root_mount_recommends_reboot() {
        // A btrfs-base data root on the host ROOT filesystem cannot be
        // umounted live — guidance must not suggest the impossible (and
        // dangerous) `umount /`.
        let text = recovery_guidance_text(&[PathBuf::from("/")], Path::new("/ws-ckpt-data"));
        assert!(text.contains("reboot the host"), "{}", text);
        assert!(!text.contains("stop ws-ckpt"), "{}", text);
        // Root mount anywhere in the device's mount set still means reboot.
        let text = recovery_guidance_text(
            &[PathBuf::from("/"), PathBuf::from("/mnt/data")],
            Path::new("/ws-ckpt-data"),
        );
        assert!(text.contains("reboot the host"), "{}", text);
    }

    #[test]
    fn recovery_guidance_unresolved_falls_back_to_fs_root() {
        let text = recovery_guidance_text(&[], Path::new("/mnt/btrfs/ws-ckpt-data"));
        assert!(
            text.contains("umount \"/mnt/btrfs/ws-ckpt-data\""),
            "{}",
            text
        );
    }

    // ── Call-structure tests via a PATH-front `btrfs` shim (#3053 review) ──
    //
    // The shim logs every `btrfs` invocation (one line per call, argv joined
    // by spaces) and then delegates to the real binary, so filesystem effects
    // stay real while assertions check the call structure. Every ignored
    // real-btrfs test holds REAL_BTRFS_TEST_LOCK for its full async lifetime;
    // PATH is restored on Drop, including on panic.

    struct BtrfsShim {
        _dir: tempfile::TempDir,
        log: PathBuf,
        saved_path: std::ffi::OsString,
    }

    impl BtrfsShim {
        /// Install the shim. With `fail_rootid_for`, ONLY
        /// `inspect-internal rootid <that exact path>` fails (exit 1); with
        /// `fail_usage`, every `filesystem usage` call fails. Everything else
        /// delegates to the real binary.
        fn install(fail_rootid_for: Option<&Path>, fail_usage: bool) -> BtrfsShim {
            let which = std::process::Command::new("which")
                .arg("btrfs")
                .output()
                .expect("spawn which");
            assert!(which.status.success(), "btrfs binary not found on PATH");
            let real = String::from_utf8_lossy(&which.stdout).trim().to_string();

            let dir = tempfile::tempdir().expect("tempdir");
            let log = dir.path().join("calls.log");
            let fail_target = fail_rootid_for
                .map(|p| p.to_string_lossy().to_string())
                .unwrap_or_default();
            let fail_usage_flag = if fail_usage { "1" } else { "" };
            let script = format!(
                concat!(
                    "#!/bin/sh\n",
                    "printf '%s\\n' \"$*\" >> '{log}'\n",
                    "if [ \"$1\" = 'inspect-internal' ] && [ \"$2\" = 'rootid' ] \\\n",
                    "   && [ -n '{fail}' ] && [ \"$3\" = '{fail}' ]; then\n",
                    "  echo 'shim: injected rootid failure' >&2\n",
                    "  exit 1\n",
                    "fi\n",
                    "if [ \"$1\" = 'filesystem' ] && [ \"$2\" = 'usage' ] \\\n",
                    "   && [ '{fail_usage}' = '1' ]; then\n",
                    "  echo 'shim: injected usage failure' >&2\n",
                    "  exit 1\n",
                    "fi\n",
                    "exec '{real}' \"$@\"\n",
                ),
                log = log.display(),
                fail = fail_target,
                fail_usage = fail_usage_flag,
                real = real
            );
            let shim = dir.path().join("btrfs");
            std::fs::write(&shim, script).expect("write shim");
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&shim, std::fs::Permissions::from_mode(0o755))
                .expect("chmod shim");

            let saved_path = std::env::var_os("PATH").unwrap_or_default();
            let new_path = format!(
                "{}:{}",
                dir.path().display(),
                std::env::var("PATH").unwrap_or_default()
            );
            std::env::set_var("PATH", new_path);
            BtrfsShim {
                _dir: dir,
                log,
                saved_path,
            }
        }

        fn calls(&self) -> Vec<String> {
            std::fs::read_to_string(&self.log)
                .unwrap_or_default()
                .lines()
                .map(str::to_owned)
                .collect()
        }

        /// Number of logged calls whose argv contains `needle`.
        fn count_containing(&self, needle: &str) -> usize {
            self.calls()
                .iter()
                .filter(|line| line.contains(needle))
                .count()
        }
    }

    impl Drop for BtrfsShim {
        fn drop(&mut self) {
            std::env::set_var("PATH", &self.saved_path);
        }
    }

    #[tokio::test]
    #[ignore = "requires root + btrfs filesystem"]
    async fn diff_reassesses_space_after_diff_commands() {
        let _test_guard = lock_real_btrfs_test().await;
        let mount = PathBuf::from("/mnt/btrfs-workspace");
        let src = mount.join("test-diff-risk-src");
        let snap = mount.join("test-diff-risk-snap");
        let _ = delete_subvolume(&snap).await;
        let _ = delete_subvolume(&src).await;
        create_subvolume(&src).await.expect("create source");
        create_snapshot(&src, &snap, true)
            .await
            .expect("create base snapshot");
        tokio::fs::write(src.join("change"), b"changed")
            .await
            .expect("write change");

        let shim = BtrfsShim::install(None, false);
        let tmp_dir = mount.join(DIFF_TMP_DIR_NAME).join("test-diff-risk-src");
        diff_against_live(&snap, &src, &tmp_dir, &mount)
            .await
            .expect("diff against live");
        let calls = shim.calls();
        let last_diff_call = calls
            .iter()
            .rposition(|call| call.starts_with("send ") || call.starts_with("receive "))
            .expect("diff command not logged");
        let usage_call = calls
            .iter()
            .rposition(|call| call.starts_with("filesystem usage "))
            .expect("space assessment not logged");
        assert!(
            usage_call > last_diff_call,
            "final cleanup must reassess after diff; calls: {:?}",
            calls
        );

        drop(shim);
        let _ = delete_subvolume(&snap).await;
        let _ = delete_subvolume(&src).await;
    }

    /// Review P1-b: when the rootid capture fails but the delete succeeds,
    /// the cleaner KICK (a transaction commit) must still run — skipping it
    /// would reproduce exactly the #3053 failure (delete queued, cleaner
    /// never woken) while returning Ok(()).
    #[tokio::test]
    #[ignore = "requires root + btrfs filesystem"]
    async fn guarded_delete_kicks_cleaner_when_rootid_capture_fails() {
        let _test_guard = lock_real_btrfs_test().await;
        let mount = PathBuf::from("/mnt/btrfs-workspace");
        let path = mount.join("test-rootid-fail-delete");
        let _ = delete_subvolume(&path).await;
        assert!(wait_clean_baseline(&mount).await, "baseline not clean");
        create_subvolume(&path).await.expect("create_subvolume");

        let shim = BtrfsShim::install(Some(&path), false);
        let commits_before = shim.count_containing("filesystem sync");
        let syncs_before = shim.count_containing("subvolume sync");

        delete_subvolume_with_risk(&path, &mount, SpaceRisk::High)
            .await
            .expect("guarded delete must succeed despite the rootid failure");
        assert!(!path.exists());
        assert!(
            shim.count_containing("filesystem sync") > commits_before,
            "cleaner kick (filesystem sync) must run even without a subvolume id"
        );
        assert_eq!(
            shim.count_containing("subvolume sync"),
            syncs_before,
            "without an id there is nothing to wait on — sync must not run"
        );
        drop(shim);
        assert!(wait_clean_baseline(&mount).await, "baseline not restored");
    }

    /// #7234: a FAILED usage probe must refuse creation, like it guards deletion.
    #[tokio::test]
    #[ignore = "requires root + btrfs filesystem"]
    async fn create_admission_refuses_when_usage_probe_fails() {
        let _test_guard = lock_real_btrfs_test().await;
        let mount = PathBuf::from("/mnt/btrfs-workspace");
        ensure_create_allowed(&mount)
            .await
            .expect("baseline admits creation");

        let shim = BtrfsShim::install(None, true);
        let err = ensure_create_allowed(&mount)
            .await
            .expect_err("usage probe failure must refuse creation");
        assert!(format!("{err:#}").contains("refusing to create subvolume"));
        assert!(err.downcast_ref::<CreateAdmissionRefused>().is_some());
        drop(shim);
    }

    /// Review P1-2: a FAILED usage probe must fail CLOSED — the delete goes
    /// through the guarded path (cleaner kick observed) instead of the plain
    /// async delete that breeds zombies in exactly this degraded regime.
    #[tokio::test]
    #[ignore = "requires root + btrfs filesystem"]
    async fn unknown_usage_fails_closed_into_guarded_path() {
        let _test_guard = lock_real_btrfs_test().await;
        let mount = PathBuf::from("/mnt/btrfs-workspace");
        let path = mount.join("test-failclosed-delete");
        let _ = delete_subvolume(&path).await;
        assert!(wait_clean_baseline(&mount).await, "baseline not clean");
        create_subvolume(&path).await.expect("create_subvolume");

        let shim = BtrfsShim::install(None, true);
        // The injected `filesystem usage` failure must classify as High...
        assert_eq!(assess_space_risk(&mount).await, SpaceRisk::High);
        let commits_before = shim.count_containing("filesystem sync");
        // ...and the space-aware delete must then run the guarded (kick) path.
        delete_subvolume_space_aware(&path, &mount)
            .await
            .expect("space-aware delete failed");
        assert!(!path.exists());
        assert!(
            shim.count_containing("filesystem sync") > commits_before,
            "guarded path (cleaner kick) must run when the usage probe fails"
        );
        drop(shim);
        assert!(wait_clean_baseline(&mount).await, "baseline not restored");
    }

    /// Review P1-c: a guarded batch pays ONE kick + ONE multi-id bounded wait
    /// + ONE visibility commit for the WHOLE batch — the worst-case added
    /// latency must be constant in batch size, not per item.
    #[tokio::test]
    #[ignore = "requires root + btrfs filesystem"]
    async fn batch_guarded_delete_uses_single_sync_wait() {
        let _test_guard = lock_real_btrfs_test().await;
        let mount = PathBuf::from("/mnt/btrfs-workspace");
        let paths: Vec<PathBuf> = (0..3)
            .map(|i| mount.join(format!("test-batch-delete-{}", i)))
            .collect();
        for p in &paths {
            let _ = delete_subvolume(p).await;
        }
        assert!(wait_clean_baseline(&mount).await, "baseline not clean");
        for p in &paths {
            create_subvolume(p).await.expect("create_subvolume");
            // A little data so the drop is real cleaner work.
            tokio::fs::write(p.join("data"), vec![0u8; 1024 * 1024])
                .await
                .expect("write data");
        }

        let shim = BtrfsShim::install(None, false);
        let commits_before = shim.count_containing("filesystem sync");
        let syncs_before = shim.count_containing("subvolume sync");

        let outcomes = delete_subvolumes_guarded(&paths, &mount).await;
        assert!(
            outcomes
                .iter()
                .all(|o| *o == SnapshotDeleteOutcome::Removed),
            "all three must be Removed, got {:?}",
            outcomes
        );
        for p in &paths {
            assert!(!p.exists());
        }
        assert_eq!(
            shim.count_containing("subvolume sync") - syncs_before,
            1,
            "the batch must share ONE bounded subvolume sync wait"
        );
        assert_eq!(
            shim.count_containing("filesystem sync") - commits_before,
            2,
            "exactly one kick commit + one visibility commit for the batch"
        );
        drop(shim);
        assert!(
            list_deleted_subvolumes(&mount).await.unwrap().is_empty(),
            "batch wait must leave no zombies behind"
        );
    }

    /// Review P1-a: on a SHARED backend the KickOnly sweep kicks the cleaner
    /// but must NOT block startup waiting on dead-list entries ws-ckpt does
    /// not own — no `subvolume sync` may run and the call must return
    /// promptly.
    #[tokio::test]
    #[ignore = "requires root + btrfs filesystem"]
    async fn shared_sweep_kicks_without_waiting_on_foreign_zombies() {
        let _test_guard = lock_real_btrfs_test().await;
        let mount = PathBuf::from("/mnt/btrfs-workspace");
        let path = mount.join("test-shared-sweep-victim");
        let _ = delete_subvolume(&path).await;
        assert!(wait_clean_baseline(&mount).await, "baseline not clean");

        create_subvolume(&path).await.expect("create_subvolume");
        tokio::fs::write(path.join("data"), vec![0u8; 4 * 1024 * 1024])
            .await
            .expect("write data");
        // Unguarded delete → a transient dead-list entry standing in for a
        // "foreign" deletion on a shared partition. It appears immediately
        // after the delete ioctl; the idle cleaner needs up to a ~30s cycle
        // to drain it, so the observation window is wide.
        delete_subvolume(&path).await.expect("plain delete");
        let mut seen = false;
        for _ in 0..50 {
            if !list_deleted_subvolumes(&mount)
                .await
                .unwrap_or_default()
                .is_empty()
            {
                seen = true;
                break;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        assert!(
            seen,
            "no dead-list entry appeared after an unguarded delete"
        );

        let shim = BtrfsShim::install(None, false);
        let commits_before = shim.count_containing("filesystem sync");
        let syncs_before = shim.count_containing("subvolume sync");

        // KickOnly has no wait budget at all — the call must return promptly.
        let started = std::time::Instant::now();
        sweep_zombie_subvolumes(&mount, ZombieSweepPolicy::KickOnly).await;
        let elapsed = started.elapsed();

        assert_eq!(
            shim.count_containing("subvolume sync") - syncs_before,
            0,
            "KickOnly sweep must NOT wait via subvolume sync on foreign entries"
        );
        // Race guard: if the (healthy, idle-cycle) cleaner happened to drain
        // the entry between our observation and the sweep's own list, the
        // sweep legitimately short-circuits without a kick.
        let dead_now = list_deleted_subvolumes(&mount).await.unwrap_or_default();
        assert!(
            shim.count_containing("filesystem sync") > commits_before || dead_now.is_empty(),
            "KickOnly sweep must still kick the cleaner with a commit when zombies are present"
        );
        assert!(
            elapsed < Duration::from_secs(60),
            "Shared sweep blocked startup for {:?} — it must be kick-only",
            elapsed
        );
        drop(shim);

        // The kick started the cleaner; the drain happens in the background.
        assert!(
            wait_clean_baseline(&mount).await,
            "cleaner did not drain after the shared-sweep kick"
        );
    }

    /// The id check is about path shape, never about a reserved prefix: a
    /// legacy-named `.diff-tmp-backup` id is a legal single component (old
    /// daemon versions let users create such formal snapshots), while
    /// separators, traversal, and the dot components are refused — including
    /// the `./` spelling that `Path::join` would silently normalize away.
    #[test]
    fn snapshot_id_single_component_is_enforced() {
        assert!(ensure_snapshot_id_is_single_component(".diff-tmp-backup").is_ok());
        assert!(ensure_snapshot_id_is_single_component(".diff-tmp-000001").is_ok());
        assert!(ensure_snapshot_id_is_single_component("ckpt-20261006T120000.000").is_ok());
        assert!(ensure_snapshot_id_is_single_component(".hidden").is_ok());
        for bad in [
            "",
            ".",
            "..",
            "a/b",
            "./.diff-tmp-backup",
            ".diff-tmp-backup/..",
            "a\u{0}b",
        ] {
            assert!(
                ensure_snapshot_id_is_single_component(bad).is_err(),
                "{bad:?} must be rejected"
            );
        }
    }

    #[test]
    fn pinned_parent_rejects_symlinked_parent_and_grandparent() {
        use std::os::unix::fs::symlink;

        let tmp = tempfile::tempdir().unwrap();
        let outside = tmp.path().join("outside-root");
        std::fs::create_dir_all(outside.join("sub")).unwrap();
        let link_parent = tmp.path().join("link-parent");
        symlink(&outside, &link_parent).unwrap();

        let err1 = PinnedParent::open_for_workspace(link_parent.join("ws").to_str().unwrap())
            .err()
            .expect("symlinked parent must be rejected");
        assert!(err1.to_string().contains("symlink"), "{err1:#}");

        let err2 = PinnedParent::open_for_workspace(link_parent.join("sub/ws").to_str().unwrap())
            .err()
            .expect("symlinked grandparent must be rejected");
        assert!(err2.to_string().contains("symlink"), "{err2:#}");
    }

    #[test]
    fn pinned_parent_init_ops_stay_confined_after_parent_swap() {
        use std::os::unix::fs::symlink;

        let tmp = tempfile::tempdir().unwrap();
        let real_parent = tmp.path().join("stage");
        let real_ws = real_parent.join("myws");
        std::fs::create_dir_all(&real_ws).unwrap();
        std::fs::write(real_ws.join("data.txt"), "hello").unwrap();

        let outside = tmp.path().join("outside-etc");
        std::fs::create_dir(&outside).unwrap();
        let subvol = tmp.path().join("subvol");
        std::fs::create_dir(&subvol).unwrap();

        let pinned = PinnedParent::open_for_workspace(real_ws.to_str().unwrap()).unwrap();
        let (_, _, backup_id) = pinned.inspect_original_dir().unwrap();
        pinned.rename_original_to_backup().unwrap();

        // Simulate attacker swapping `stage` -> symlink to `outside-etc` during rsync!
        let moved_parent = tmp.path().join("stage-old");
        std::fs::rename(&real_parent, &moved_parent).unwrap();
        symlink(&outside, &real_parent).unwrap();

        // Parent-path re-check must fail closed once the parent path changed.
        assert!(pinned.verify_parent_path_unchanged().is_err());

        // Fd-pinned operations stay confined to the original parent fd.
        pinned.verify_backup_identity(&backup_id).unwrap();
        pinned.symlink_original_to_subvol(&subvol).unwrap();
        pinned.verify_original_symlink(&subvol).unwrap();
        pinned.remove_verified_backup_tree(&backup_id).unwrap();

        // `outside-etc` must remain 100% untouched; symlink was created in `moved_parent`.
        assert_eq!(std::fs::read_dir(&outside).unwrap().count(), 0);
        assert_eq!(
            std::fs::read_link(moved_parent.join("myws")).unwrap(),
            subvol
        );
        assert!(!moved_parent.join("myws.pre-init-bak").exists());
    }

    #[test]
    fn retired_backups_lists_only_unfinished_deletions() {
        let tmp = tempfile::tempdir().unwrap();
        for name in ["ws", "ws.pre-init-bak", ".ws-ckpt-discard.42", "other"] {
            std::fs::create_dir(tmp.path().join(name)).unwrap();
        }
        let ws = tmp.path().join("ws");
        let pinned = PinnedParent::open_for_workspace(ws.to_str().unwrap()).unwrap();
        let expected = vec![tmp.path().join(".ws-ckpt-discard.42")];
        // The scan must not consume the pinned descriptor's directory offset.
        assert_eq!(pinned.retired_backups().unwrap(), expected);
        assert_eq!(pinned.retired_backups().unwrap(), expected);
    }

    #[test]
    fn failed_backup_removal_never_leaves_partial_tree_under_backup_name() {
        use std::os::unix::fs::PermissionsExt;

        // root can open a mode-0 directory, so the removal would not fail.
        if nix::unistd::Uid::effective().is_root() {
            return;
        }
        let tmp = tempfile::tempdir().unwrap();
        let ws = tmp.path().join("ws");
        std::fs::create_dir_all(ws.join("locked")).unwrap();
        std::fs::write(ws.join("file.txt"), "user data").unwrap();

        let pinned = PinnedParent::open_for_workspace(ws.to_str().unwrap()).unwrap();
        let (_, _, backup_id) = pinned.inspect_original_dir().unwrap();
        pinned.rename_original_to_backup().unwrap();
        let locked = tmp.path().join("ws.pre-init-bak/locked");
        std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o000)).unwrap();

        let result = pinned.remove_verified_backup_tree(&backup_id);

        let backup_left = tmp.path().join("ws.pre-init-bak").exists();
        for entry in std::fs::read_dir(tmp.path()).unwrap() {
            let locked = entry.unwrap().path().join("locked");
            let _ = std::fs::set_permissions(locked, std::fs::Permissions::from_mode(0o700));
        }
        assert!(
            result.is_err(),
            "the locked directory must stop the removal"
        );
        assert!(!backup_left, "a partial tree must not keep the backup name");
    }

    #[test]
    fn rename_noreplace_fails_closed_on_enosys_einval_and_propagates_other_errors() {
        use std::ffi::OsStr;

        for errno in [Errno::ENOSYS, Errno::EINVAL] {
            let err = super::super::fd_fs::rename_noreplace_with(
                OsStr::new("ws"),
                OsStr::new("ws.pre-init-bak"),
                |_from, _to, flags| {
                    assert_eq!(flags, nix::fcntl::RenameFlags::RENAME_NOREPLACE);
                    Err(errno)
                },
            )
            .unwrap_err();
            assert!(
                err.to_string().contains("RENAME_NOREPLACE"),
                "{errno}: {err:#}"
            );
        }
        for errno in [Errno::EEXIST, Errno::EACCES] {
            let err = super::super::fd_fs::rename_noreplace_with(
                OsStr::new("ws"),
                OsStr::new("ws.pre-init-bak"),
                |_from, _to, _flags| Err(errno),
            )
            .unwrap_err();
            assert_eq!(err.downcast_ref::<Errno>(), Some(&errno));
        }
    }

    #[tokio::test]
    async fn migrate_backup_fd_rsync_reads_pinned_backup_even_after_parent_recreation() {
        let tmp = tempfile::tempdir().unwrap();
        let parent = tmp.path().join("parent");
        let moved = tmp.path().join("parent-moved");
        let backup = parent.join("myws.pre-init-bak");
        std::fs::create_dir_all(&backup).unwrap();
        std::fs::write(backup.join("real.txt"), "original-payload").unwrap();

        let subvol = tmp.path().join("subvol");
        std::fs::create_dir(&subvol).unwrap();

        let pinned =
            PinnedParent::open_for_workspace(parent.join("myws").to_str().unwrap()).unwrap();
        let (backup_fd, _backup_id) = pinned.open_backup_dir().unwrap();

        // Rename parent away and recreate the same pathname with decoy data.
        std::fs::rename(&parent, &moved).unwrap();
        let decoy_backup = parent.join("myws.pre-init-bak");
        std::fs::create_dir_all(&decoy_backup).unwrap();
        std::fs::write(decoy_backup.join("decoy.txt"), "attacker-data").unwrap();

        migrate_backup_fd_rsync(backup_fd, &subvol).await.unwrap();

        assert_eq!(
            std::fs::read_to_string(subvol.join("real.txt")).unwrap(),
            "original-payload"
        );
        assert!(
            !subvol.join("decoy.txt").exists(),
            "rsync must read from the pinned backup fd, never the recreated parent path"
        );
    }

    #[tokio::test]
    async fn restore_orphan_backup_rejects_symlinked_parent_without_modifying_outside() {
        use std::os::unix::fs::symlink;

        let tmp = tempfile::tempdir().unwrap();
        let outside = tmp.path().join("outside");
        let fake_bak = outside.join("ws.pre-init-bak");
        std::fs::create_dir_all(&fake_bak).unwrap();
        std::fs::write(fake_bak.join("f.txt"), "keep").unwrap();

        let link_parent = tmp.path().join("link");
        symlink(&outside, &link_parent).unwrap();

        let err = restore_orphan_backup(link_parent.join("ws").to_str().unwrap(), None)
            .await
            .unwrap_err();
        assert!(err.to_string().contains("symlink"), "{err:#}");
        assert!(fake_bak.exists(), "outside backup must not be moved");
        assert!(!outside.join("ws").exists());
    }

    #[test]
    fn verify_init_target_and_moved_backup_reject_swap_and_symlink() {
        use std::os::unix::fs::MetadataExt;

        let dir = tempfile::tempdir().unwrap();
        let parent = dir.path().join("owner-parent");
        let ws = parent.join("ws");
        std::fs::create_dir_all(&ws).unwrap();
        let ws_canon = std::fs::canonicalize(&ws).unwrap();
        let ws_meta = std::fs::symlink_metadata(&ws_canon).unwrap();
        let parent_meta = std::fs::symlink_metadata(ws_canon.parent().unwrap()).unwrap();
        let expected = ws_ckpt_common::backend::VerifiedInitTarget {
            peer_uid: ws_meta.uid(),
            canonical_path: ws_canon.clone(),
            target_dev: ws_meta.dev(),
            target_ino: ws_meta.ino(),
            parent_dev: Some(parent_meta.dev()),
            parent_ino: Some(parent_meta.ino()),
        };

        assert!(verify_init_target_identity(&ws_canon, &expected).is_ok());
        assert!(verify_resolved_init_target(&ws_canon, &expected).is_ok());
        assert!(verify_moved_backup_identity(&ws_canon, &expected).is_ok());

        // Swapping to a different directory (different inode) must fail closed with typed error.
        let replacement = parent.join("replacement");
        std::fs::create_dir(&replacement).unwrap();
        let displaced = parent.join("displaced");
        std::fs::rename(&ws, &displaced).unwrap();
        std::fs::rename(&replacement, &ws).unwrap();
        assert!(verify_init_target_identity(&ws_canon, &expected)
            .unwrap_err()
            .downcast_ref::<InitPermissionDenied>()
            .is_some());
        assert!(verify_moved_backup_identity(&ws_canon, &expected)
            .unwrap_err()
            .downcast_ref::<InitPermissionDenied>()
            .is_some());

        // Symlink pointing elsewhere + post-resolve canonical mismatch must fail closed before rename.
        std::fs::remove_dir(&ws).unwrap();
        std::os::unix::fs::symlink(&displaced, &ws).unwrap();
        let resolved_other = std::fs::canonicalize(&ws).unwrap();
        assert!(verify_init_target_identity(&ws_canon, &expected)
            .unwrap_err()
            .downcast_ref::<InitPermissionDenied>()
            .is_some());
        assert!(verify_resolved_init_target(&resolved_other, &expected)
            .unwrap_err()
            .downcast_ref::<InitPermissionDenied>()
            .is_some());
        assert!(verify_moved_backup_identity(&ws_canon, &expected)
            .unwrap_err()
            .downcast_ref::<InitPermissionDenied>()
            .is_some());

        // Swapping the parent directory to a symlink must also fail closed with typed error.
        let real_parent_backup = dir.path().join("owner-parent-real");
        std::fs::remove_file(&ws).unwrap();
        std::fs::rename(&displaced, &ws).unwrap();
        std::fs::rename(&parent, &real_parent_backup).unwrap();
        std::os::unix::fs::symlink(&real_parent_backup, &parent).unwrap();
        assert!(verify_init_target_identity(&ws, &expected)
            .unwrap_err()
            .downcast_ref::<InitPermissionDenied>()
            .is_some());

        // Wrong peer_uid must fail closed even on the original inode.
        let wrong_uid = ws_ckpt_common::backend::VerifiedInitTarget {
            peer_uid: expected.peer_uid.wrapping_add(1),
            ..expected
        };
        assert!(
            verify_init_target_identity(&real_parent_backup.join("ws"), &wrong_uid)
                .unwrap_err()
                .downcast_ref::<InitPermissionDenied>()
                .is_some()
        );
    }

    #[tokio::test]
    async fn orphan_helpers_enforce_pinned_peer_uid_and_reject_symlinks() {
        use std::os::unix::fs::{symlink, MetadataExt};

        let tmp = tempfile::tempdir().unwrap();
        let parent = tmp.path().join("owned");
        let ws = parent.join("ws");
        let bak = parent.join("ws.pre-init-bak");
        let subvol = tmp.path().join("subvol");
        std::fs::create_dir_all(&bak).unwrap();
        std::fs::write(bak.join("data.txt"), b"keep").unwrap();
        let owner_uid = std::fs::symlink_metadata(&parent).unwrap().uid();
        let wrong_uid = if owner_uid == 65_534 { 65_533 } else { 65_534 };

        assert!(authorize_unregistered_path(ws.to_str().unwrap(), wrong_uid).is_err());
        assert!(authorize_unregistered_path("relative/ws", owner_uid).is_err());
        let link_parent = tmp.path().join("link-parent");
        symlink(&parent, &link_parent).unwrap();
        assert!(
            authorize_unregistered_path(link_parent.join("ws").to_str().unwrap(), owner_uid)
                .is_err()
        );
        assert!(
            recover_orphan_backup(ws.to_str().unwrap(), &subvol, Some(wrong_uid))
                .await
                .unwrap_err()
                .downcast_ref::<InitPermissionDenied>()
                .is_some()
        );
        assert!(restore_orphan_backup(ws.to_str().unwrap(), Some(wrong_uid))
            .await
            .unwrap_err()
            .downcast_ref::<InitPermissionDenied>()
            .is_some());

        symlink(tmp.path().join("dangling"), &ws).unwrap();
        assert!(authorize_unregistered_path(ws.to_str().unwrap(), owner_uid).is_err());
        assert!(restore_orphan_backup(ws.to_str().unwrap(), Some(owner_uid))
            .await
            .unwrap_err()
            .downcast_ref::<InitPermissionDenied>()
            .is_some());
        std::fs::remove_file(&ws).unwrap();

        recover_orphan_backup(ws.to_str().unwrap(), &subvol, Some(owner_uid))
            .await
            .unwrap();
        assert!(ws.join("data.txt").is_file());
    }
}
