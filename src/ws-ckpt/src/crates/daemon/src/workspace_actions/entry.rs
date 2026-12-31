//! Detach a public entry before unlinking it. A parent-directory writer
//! can replace the public name at any time, even after a successful readlink.

use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::path::Path;

use anyhow::{ensure, Context, Result};
use nix::errno::Errno;
use nix::fcntl::{openat, readlinkat, renameat2, AtFlags, OFlag, RenameFlags};
use nix::sys::stat::{fstat, fstatat, mkdirat, Mode};
use nix::unistd::{fsync, unlinkat, Uid, UnlinkatFlags};
use sha2::{Digest, Sha256};

use crate::backends::fd_fs::open_nofollow_dir;

pub(crate) async fn unlink_owned(path: &Path, expected: &Path) -> Result<()> {
    let (path, expected) = (path.to_owned(), expected.to_owned());
    crate::pending_writes::spawn_blocking(move || {
        detach(&path, &expected, || {}).with_context(|| format!("remove managed link {path:?}"))
    })
    .await?
}

fn staging_name(expected: &Path) -> String {
    let key = Sha256::digest(expected.as_os_str().as_encoded_bytes());
    format!(".ws-ckpt-unlink-{}", hex::encode(&key[..12]))
}

fn detach(path: &Path, expected: &Path, before_move: impl FnOnce()) -> Result<()> {
    let parent = open_nofollow_dir(path.parent().context("missing parent")?)?;
    let public = Some(parent.as_raw_fd());
    let name = path.file_name().context("missing entry name")?;
    // The same name after a crash lets replay finish a move or return a
    // replacement. Never recursively delete the staging directory.
    let dir = staging_name(expected);
    let dir = dir.as_str();
    // Pin the link itself. Even a new symlink with an identical target must
    // not inherit the identity we validated before detaching the public name.
    let flags = OFlag::O_PATH | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC;
    let current = match openat(public, name, flags, Mode::empty()) {
        Ok(fd) => {
            // SAFETY: openat returned a fresh, exclusively owned descriptor.
            let link = unsafe { OwnedFd::from_raw_fd(fd) };
            let target = readlinkat(Some(link.as_raw_fd()), "")
                .with_context(|| format!("expected a managed link at {path:?}, move the replacement aside before restarting"))?;
            ensure!(target == expected, "unexpected link target at {path:?}");
            Some(link)
        }
        Err(Errno::ENOENT) => None,
        Err(e) => return Err(e.into()),
    };
    if current.is_some() {
        match mkdirat(public, dir, Mode::S_IRWXU) {
            Ok(()) => fsync(parent.as_raw_fd())?,
            Err(Errno::EEXIST) => {}
            Err(e) => return Err(e.into()),
        }
    }
    let flags = OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC;
    let raw = match openat(public, dir, flags, Mode::empty()) {
        Ok(fd) => fd,
        Err(Errno::ENOENT) if current.is_none() => return Ok(()),
        Err(e) => return Err(e.into()),
    };
    // SAFETY: openat returned a fresh, exclusively owned descriptor.
    let staging = unsafe { OwnedFd::from_raw_fd(raw) };
    let private = Some(staging.as_raw_fd());
    let meta = fstat(raw)?;
    ensure!(
        meta.st_uid == Uid::effective().as_raw() && meta.st_mode & 0o7777 == 0o700,
        "unsafe staging directory {dir}"
    );
    let slot = "entry";
    if current.is_some() {
        before_move();
        renameat2(public, name, private, slot, RenameFlags::RENAME_NOREPLACE)?;
        fsync(raw)?;
        fsync(parent.as_raw_fd())?;
    }
    match fstatat(private, slot, AtFlags::AT_SYMLINK_NOFOLLOW) {
        Err(Errno::ENOENT) if current.is_none() => {}
        Err(e) => return Err(e.into()),
        Ok(actual) => {
            let unchanged = match &current {
                Some(link) => {
                    let old = fstat(link.as_raw_fd())?;
                    old.st_dev == actual.st_dev && old.st_ino == actual.st_ino
                }
                None => true,
            };
            if !unchanged || !readlinkat(private, slot).is_ok_and(|link| link == expected) {
                // A replacement won the race. Never overwrite a second arrival.
                renameat2(private, slot, public, name, RenameFlags::RENAME_NOREPLACE)
                    .with_context(|| format!("entry changed, preserve {dir}/{slot} beside {path:?} for manual recovery"))?;
                fsync(parent.as_raw_fd())?;
                fsync(raw)?;
                anyhow::bail!("entry changed at {path:?}, replacement restored");
            }
            unlinkat(private, slot, UnlinkatFlags::NoRemoveDir)?;
            fsync(raw)?;
        }
    }
    let visible = fstatat(public, dir, AtFlags::AT_SYMLINK_NOFOLLOW)?;
    ensure!(
        visible.st_dev == meta.st_dev && visible.st_ino == meta.st_ino,
        "staging directory changed"
    );
    unlinkat(public, dir, UnlinkatFlags::RemoveDir)?;
    fsync(parent.as_raw_fd())?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::os::unix::fs::{symlink, DirBuilderExt, MetadataExt};

    #[test]
    fn replacement_between_validation_and_detach_is_preserved() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("fork");
        let expected = Path::new("/managed/live");
        symlink(expected, &path).unwrap();
        let replacement = dir.path().join("replacement");
        fs::write(&replacement, "new user data").unwrap();
        let error =
            detach(&path, expected, || fs::rename(&replacement, &path).unwrap()).unwrap_err();
        assert!(error.to_string().contains("replacement restored"));
        assert!(detach(&path, expected, || {}).is_err());
        assert_eq!(fs::read_to_string(&path).unwrap(), "new user data");
        fs::rename(&path, &replacement).unwrap();
        detach(&path, expected, || {}).unwrap();
        assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
    }

    #[test]
    fn a_new_link_to_the_same_target_keeps_its_identity() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("fork");
        let expected = Path::new("/managed/live");
        let new_link = dir.path().join("new");
        symlink(expected, &path).unwrap();
        symlink(expected, &new_link).unwrap();
        let inode = fs::symlink_metadata(&new_link).unwrap().ino();
        assert!(detach(&path, expected, || fs::rename(&new_link, &path).unwrap()).is_err());
        assert_eq!(fs::symlink_metadata(path).unwrap().ino(), inode);
    }

    #[test]
    fn restart_after_detach_returns_a_staged_regular_file() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("fork");
        let expected = Path::new("/managed/live");
        let stage = dir.path().join(staging_name(expected));
        fs::DirBuilder::new().mode(0o700).create(&stage).unwrap();
        fs::write(stage.join("entry"), "preserved").unwrap();
        assert!(detach(&path, expected, || {}).is_err());
        assert_eq!(fs::read_to_string(&path).unwrap(), "preserved");
        fs::rename(&path, dir.path().join("saved")).unwrap();
        detach(&path, expected, || {}).unwrap();
        assert!(!stage.exists());
    }

    #[test]
    fn only_the_expected_managed_link_is_removed() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("fork");
        let target = dir.path().join("target");
        fs::write(&target, "live data").unwrap();
        symlink(&target, &path).unwrap();
        assert!(detach(&path, Path::new("/other"), || {}).is_err());
        assert_eq!(fs::read_link(&path).unwrap(), target);
        detach(&path, &target, || {}).unwrap();
        detach(&path, &target, || {}).unwrap();
        assert!(!path.is_symlink());
        assert_eq!(fs::read_to_string(target).unwrap(), "live data");
    }
}
