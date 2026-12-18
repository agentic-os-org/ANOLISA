//! Reject detected settings conflicts and retain displaced files that fail verification.

use crate::{Error, Result};
use std::{
    fs::{self, File, OpenOptions},
    io::{Read, Write},
    os::unix::{
        ffi::OsStrExt,
        fs::{MetadataExt, OpenOptionsExt},
    },
    path::Path,
};

pub(super) fn read(path: &Path) -> Result<Vec<u8>> {
    let mut file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    let metadata = file.metadata()?;
    if !metadata.is_file()
        || metadata.uid() != unsafe { libc::geteuid() }
        || metadata.mode() & 0o022 != 0
        || metadata.nlink() != 1
    {
        return Err(format!("unsafe native file: {}", path.display()).into());
    }
    let mut bytes = Vec::new();
    Read::by_ref(&mut file)
        .take(1024 * 1024 + 1)
        .read_to_end(&mut bytes)?;
    if bytes.len() > 1024 * 1024 {
        return Err("native file exceeds 1 MiB".into());
    }
    Ok(bytes)
}

pub(super) fn create(path: &Path, bytes: &[u8]) -> Result<()> {
    let parent = path.parent().ok_or("native settings have no parent")?;
    let mut next = tempfile::NamedTempFile::new_in(parent)?;
    next.write_all(bytes)?;
    next.as_file().sync_all()?;
    next.persist_noclobber(path).map_err(|error| error.error)?;
    sync_parent(parent).map_err(after_publication)
}

fn sync_parent(parent: &Path) -> Result<()> {
    File::open(parent)?.sync_all()?;
    Ok(())
}

fn after_publication(error: Error) -> Error {
    Error::AfterPublication(Box::new(error))
}

pub(super) fn update(
    path: &Path,
    change: impl FnOnce(&mut serde_json::Value) -> Result<()>,
) -> Result<()> {
    let original = read(path)?;
    let mut value: serde_json::Value = serde_json::from_slice(&original)?;
    let previous = value.clone();
    change(&mut value)?;
    if read(path)? != original {
        return Err("native settings changed before publication".into());
    }
    if value == previous {
        return Ok(());
    }
    let parent = path.parent().ok_or("native settings have no parent")?;
    let mut next = tempfile::NamedTempFile::new_in(parent)?;
    next.write_all(&serde_json::to_vec(&value)?)?;
    next.as_file().sync_all()?;
    if read(path)? != original {
        return Err("native settings changed before publication".into());
    }
    let source = std::ffi::CString::new(next.path().as_os_str().as_bytes())?;
    let destination = std::ffi::CString::new(path.as_os_str().as_bytes())?;
    // Exchange retains the actual displaced inode, including racing native writes.
    // SAFETY: both terminated path buffers remain live during renameat2.
    if unsafe {
        libc::renameat2(
            libc::AT_FDCWD,
            source.as_ptr(),
            libc::AT_FDCWD,
            destination.as_ptr(),
            libc::RENAME_EXCHANGE,
        )
    } != 0
    {
        return Err(std::io::Error::last_os_error().into());
    }
    finish_exchange(parent, next, &original).map_err(after_publication)
}

fn finish_exchange(
    parent: &Path,
    mut displaced: tempfile::NamedTempFile,
    original: &[u8],
) -> Result<()> {
    // The temporary name now holds the user's file. Only a verified snapshot is disposable.
    displaced.disable_cleanup(true);
    let cause = match sync_parent(parent).and_then(|()| read(displaced.path())) {
        Ok(bytes) if bytes == original => return Ok(displaced.close()?),
        Ok(_) => "concurrent native settings write".into(),
        Err(error) => error.to_string(),
    };
    Err(format!(
        "{cause}. Displaced settings retained at {}. Review before retrying",
        displaced.path().display()
    )
    .into())
}

pub(super) fn directory(path: &Path) -> Result<()> {
    let metadata = fs::symlink_metadata(path)?;
    if !metadata.is_dir()
        || metadata.uid() != unsafe { libc::geteuid() }
        || metadata.mode() & 0o022 != 0
        || path.canonicalize()? != path
    {
        return Err(format!(
            "native directory must be canonical, same-user and not group/world writable: {}",
            path.display()
        )
        .into());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::{symlink, PermissionsExt};

    #[test]
    fn exchange_keeps_unverified_settings_and_reports_the_recovery_path() {
        let root = tempfile::tempdir().unwrap();
        let missing = root.path().join("missing");
        for (parent, mode, original) in [
            (missing.as_path(), 0o600, "edited"),
            (root.path(), 0o666, "edited"),
            (root.path(), 0o600, "original"),
        ] {
            let mut displaced = tempfile::NamedTempFile::new_in(root.path()).unwrap();
            let path = displaced.path().to_owned();
            displaced.write_all(b"edited").unwrap();
            fs::set_permissions(&path, fs::Permissions::from_mode(mode)).unwrap();
            let error = finish_exchange(parent, displaced, original.as_bytes()).unwrap_err();
            assert!(error.to_string().contains(&path.display().to_string()));
            assert_eq!(fs::read(path).unwrap(), b"edited");
        }
    }

    #[test]
    fn settings_updates_preserve_native_data_and_reject_symlinks_and_racing_edits() {
        let parent = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../target/attachment-tests");
        fs::create_dir_all(&parent).unwrap();
        let directory = tempfile::tempdir_in(parent).unwrap();
        let path = directory.path().join("settings.json");
        fs::write(&path, b"{\"native\":true}").unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
        update(&path, |value| {
            value["added"] = serde_json::json!(1);
            Ok(())
        })
        .unwrap();
        assert_eq!(
            serde_json::from_slice::<serde_json::Value>(&read(&path).unwrap()).unwrap(),
            serde_json::json!({"native":true,"added":1})
        );
        let result = update(&path, |value| {
            value["added"] = serde_json::json!(2);
            fs::write(&path, b"{\"concurrent\":true}")?;
            Ok(())
        });
        assert!(matches!(result, Err(Error::Invalid(_))));
        assert_eq!(read(&path).unwrap(), b"{\"concurrent\":true}");
        let alias = directory.path().join("alias");
        symlink(&path, &alias).unwrap();
        assert!(update(&alias, |_| Ok(())).is_err());
        fs::set_permissions(&path, fs::Permissions::from_mode(0o666)).unwrap();
        assert!(read(&path).is_err());
    }
}
