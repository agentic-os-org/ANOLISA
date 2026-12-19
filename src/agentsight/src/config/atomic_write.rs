//! Same-directory replacement for configuration files.
use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};

pub(crate) fn write_config_atomically(path: &Path, content: &str) -> std::io::Result<()> {
    write_with_permissions(path, content, None)
}

#[cfg(feature = "server")]
pub(crate) fn write_private_config_atomically(path: &Path, content: &str) -> std::io::Result<()> {
    #[cfg(unix)]
    let permissions = {
        use std::os::unix::fs::PermissionsExt;
        Some(std::fs::Permissions::from_mode(0o600))
    };
    #[cfg(not(unix))]
    let permissions = None;
    write_with_permissions(path, content, permissions)
}

#[cfg(unix)]
fn check_owner_uid(owner_uid: u32, expected_uid: u32, path: &Path) -> std::io::Result<()> {
    if owner_uid != expected_uid {
        return Err(std::io::Error::new(
            std::io::ErrorKind::PermissionDenied,
            format!(
                "refusing config write for {} owned by uid {owner_uid}",
                path.display()
            ),
        ));
    }
    Ok(())
}

fn resolve_config_destination(path: &Path) -> std::io::Result<std::path::PathBuf> {
    let destination = match std::fs::symlink_metadata(path) {
        Ok(metadata) if metadata.file_type().is_symlink() => {
            #[cfg(unix)]
            let euid = {
                use std::os::unix::fs::MetadataExt;
                let euid = unsafe { libc::geteuid() };
                check_owner_uid(metadata.uid(), euid, path)?;
                euid
            };
            match std::fs::canonicalize(path) {
                Ok(target) => {
                    let target_meta = std::fs::symlink_metadata(&target)?;
                    if !target_meta.is_file() {
                        return Err(std::io::Error::new(
                            std::io::ErrorKind::InvalidInput,
                            format!(
                                "refusing to overwrite non-regular symlink target {}",
                                target.display()
                            ),
                        ));
                    }
                    #[cfg(unix)]
                    {
                        use std::os::unix::fs::MetadataExt;
                        check_owner_uid(target_meta.uid(), euid, &target)?;
                    }
                    target
                }
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                    let target = std::fs::read_link(path)?;
                    let resolved = if target.is_absolute() {
                        target
                    } else {
                        path.parent().unwrap_or_else(|| Path::new(".")).join(target)
                    };
                    #[cfg(unix)]
                    if let Some(parent) = resolved.parent().filter(|p| !p.as_os_str().is_empty()) {
                        use std::os::unix::fs::MetadataExt;
                        let parent_meta = std::fs::symlink_metadata(parent)?;
                        if parent_meta.file_type().is_symlink() {
                            return Err(std::io::Error::new(
                                std::io::ErrorKind::InvalidInput,
                                format!(
                                    "refusing to write config inside symlink directory {}",
                                    parent.display()
                                ),
                            ));
                        }
                        check_owner_uid(parent_meta.uid(), euid, parent)?;
                    }
                    resolved
                }
                Err(error) => return Err(error),
            }
        }
        Ok(_) => path.to_path_buf(),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => path.to_path_buf(),
        Err(error) => return Err(error),
    };
    if let Some(parent) = destination.parent().filter(|p| !p.as_os_str().is_empty())
        && let Ok(metadata) = std::fs::symlink_metadata(parent)
        && metadata.file_type().is_symlink()
    {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            format!(
                "refusing to write config inside symlink directory {}",
                parent.display()
            ),
        ));
    }
    Ok(destination)
}

fn write_with_permissions(
    path: &Path,
    content: &str,
    requested: Option<std::fs::Permissions>,
) -> std::io::Result<()> {
    use std::io::Write;

    static TEMP_SEQUENCE: AtomicU64 = AtomicU64::new(0);

    let destination = resolve_config_destination(path)?;
    let permissions = match requested {
        Some(permissions) => Some(permissions),
        None => match std::fs::metadata(&destination) {
            Ok(metadata) => Some(metadata.permissions()),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => None,
            Err(error) => return Err(error),
        },
    };

    for _ in 0..64 {
        let sequence = TEMP_SEQUENCE.fetch_add(1, Ordering::Relaxed);
        let temporary =
            destination.with_extension(format!("tmp.{}.{}", std::process::id(), sequence));
        let mut options = std::fs::OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
            options.custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC);
            if let Some(permissions) = &permissions {
                options.mode(permissions.mode());
            }
        }
        let mut file = match options.open(&temporary) {
            Ok(file) => file,
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(error),
        };

        let write_result = (|| {
            if let Some(permissions) = &permissions {
                file.set_permissions(permissions.clone())?;
            }
            file.write_all(content.as_bytes())?;
            file.sync_all()
        })();
        drop(file);
        // A same-directory rename exposes either complete generation, never
        // the truncate-then-write window to a concurrent trace/serve worker.
        let result = write_result.and_then(|()| std::fs::rename(&temporary, &destination));
        if result.is_err() {
            let _ = std::fs::remove_file(&temporary);
        }
        return result;
    }

    Err(std::io::Error::from(std::io::ErrorKind::AlreadyExists))
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    #[test]
    fn write_config_atomically_guards_symlink_targets_and_owners() {
        assert!(check_owner_uid(1000, 0, Path::new("/etc/shadow")).is_err());
        assert!(check_owner_uid(0, 0, Path::new("/etc/agentsight.json")).is_ok());

        let dir = tempfile::tempdir().unwrap();
        let target_dir = dir.path().join("subdir");
        std::fs::create_dir(&target_dir).unwrap();
        let dir_target_link = dir.path().join("to-dir.json");
        symlink(&target_dir, &dir_target_link).unwrap();
        assert!(write_config_atomically(&dir_target_link, "evil").is_err());

        let symlink_dir = dir.path().join("link-dir");
        symlink(&target_dir, &symlink_dir).unwrap();
        assert!(write_config_atomically(&symlink_dir.join("out.json"), "evil").is_err());

        let dangling_into_symlink_dir = dir.path().join("dangling-link-dir.json");
        symlink(symlink_dir.join("out.json"), &dangling_into_symlink_dir).unwrap();
        assert!(write_config_atomically(&dangling_into_symlink_dir, "evil").is_err());

        let regular = dir.path().join("managed.json");
        let valid_link = dir.path().join("config.json");
        symlink(&regular, &valid_link).unwrap();
        write_config_atomically(&valid_link, "first").unwrap();
        write_config_atomically(&valid_link, "second").unwrap();
        assert_eq!(std::fs::read_to_string(&regular).unwrap(), "second");
    }
}
