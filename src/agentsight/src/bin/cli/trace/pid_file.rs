use anyhow::{Context, Result, ensure};
use std::fs::{self, DirBuilder};
use std::io::ErrorKind;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, PermissionsExt};
use std::path::{Component, Path, PathBuf};

const SYSTEM_DIR: &str = "/run/agentsight";

fn default_dir(uid: u32, runtime_dir: Option<&Path>) -> PathBuf {
    if uid == 0 {
        PathBuf::from(SYSTEM_DIR)
    } else if let Some(dir) = runtime_dir.filter(|dir| dir.is_absolute()) {
        dir.to_owned()
    } else {
        PathBuf::from("/run/user").join(uid.to_string())
    }
}

pub(super) fn prepare(custom: Option<&Path>) -> Result<PathBuf> {
    // SAFETY: geteuid has no preconditions.
    let uid = unsafe { libc::geteuid() };
    let runtime = std::env::var_os("XDG_RUNTIME_DIR");
    let path = match custom {
        Some(path) => std::path::absolute(path)?,
        None => default_dir(uid, runtime.as_deref().map(Path::new)).join("agentsight.pid"),
    };
    validate(&path, uid)
        .with_context(|| format!("{} (use --pid-file in a directory you own)", path.display()))?;
    Ok(path)
}

fn validate(path: &Path, uid: u32) -> Result<()> {
    ensure!(
        path.file_name().is_some() && !path.components().any(|c| c == Component::ParentDir),
        "expected a file path without '..'"
    );
    let parent = path.parent().context("missing PID directory")?;

    // daemonize opens the path after the fork. Check the entire directory
    // chain from the root so another user cannot replace a validated entry.
    let mut can_create = uid == 0;
    let mut dir = PathBuf::new();
    for component in parent.components() {
        dir.push(component);
        if dir == Path::new(SYSTEM_DIR) && dir == parent && uid == 0 {
            match DirBuilder::new().mode(0o755).create(&dir) {
                Ok(()) => fs::set_permissions(&dir, fs::Permissions::from_mode(0o755))?,
                Err(e) if e.kind() == ErrorKind::AlreadyExists => {}
                Err(e) => return Err(e.into()),
            }
        }
        let meta = fs::symlink_metadata(&dir)
            .with_context(|| format!("cannot inspect {}", dir.display()))?;
        ensure!(
            !meta.file_type().is_symlink(),
            "PID directory {} is a symbolic link; use its physical path",
            dir.display()
        );
        let trusted_owner = meta.uid() == uid || meta.uid() == 0;
        // A sticky ancestor such as /tmp protects an already-owned child.
        // The immediate parent must protect the PID name even when absent.
        let sticky_ancestor = dir != parent && meta.mode() & 0o1000 != 0;
        ensure!(
            meta.is_dir() && trusted_owner && (meta.mode() & 0o022 == 0 || sticky_ancestor),
            "untrusted PID directory {}",
            dir.display()
        );
        if dir == parent && uid != 0 {
            ensure!(
                meta.uid() == uid && meta.mode() & 0o100 != 0,
                "PID directory must be owned and searchable by the daemon user"
            );
            can_create = meta.mode() & 0o200 != 0;
        }
    }
    match fs::symlink_metadata(path) {
        Ok(meta) => validate_existing(&meta, uid)?,
        Err(e) if e.kind() == ErrorKind::NotFound => {
            ensure!(
                can_create,
                "creating a PID file requires a writable PID directory"
            );
        }
        Err(e) => return Err(e.into()),
    }
    Ok(())
}

fn validate_existing(meta: &fs::Metadata, uid: u32) -> Result<()> {
    ensure!(
        meta.is_file()
            && meta.uid() == uid
            && meta.nlink() == 1
            && meta.mode() & 0o022 == 0
            && (uid == 0 || meta.mode() & 0o200 != 0),
        "existing PID file must be a writable, single-link regular file owned by the daemon user and protected from writes by others"
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    #[test]
    fn root_and_user_runtime_defaults() {
        let xdg = Path::new("/run/test-user");
        assert_eq!(default_dir(0, Some(xdg)), Path::new("/run/agentsight"));
        assert_eq!(default_dir(1001, Some(xdg)), xdg);
        assert_eq!(
            default_dir(1001, Some(Path::new("relative"))),
            Path::new("/run/user/1001")
        );
    }

    #[test]
    fn validates_new_and_existing_pid_in_owned_directory() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("test.pid");
        assert_eq!(prepare(Some(&path)).unwrap(), path);
        fs::write(&path, "123\n").unwrap();
        assert_eq!(prepare(Some(&path)).unwrap(), path);
        assert_eq!(fs::read_to_string(path).unwrap(), "123\n");
    }

    #[test]
    fn rejects_directory_and_symbolic_link_entries() {
        let dir = tempfile::tempdir().unwrap();
        let entry = dir.path().join("entry");
        fs::create_dir(&entry).unwrap();
        assert!(prepare(Some(&entry)).is_err());
        let alias = dir.path().join("alias");
        symlink("unused", &alias).unwrap();
        assert!(prepare(Some(&alias)).is_err());
    }

    #[test]
    fn existing_file_permissions_depend_on_its_owner_and_link_count() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("test.pid");
        fs::File::create(&path).unwrap();
        let meta = path.metadata().unwrap();
        assert!(validate_existing(&meta, meta.uid() ^ 1).is_err());
        fs::set_permissions(&path, fs::Permissions::from_mode(0o660)).unwrap();
        assert!(prepare(Some(&path)).is_err());
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
        fs::hard_link(&path, dir.path().join("alias")).unwrap();
        assert!(prepare(Some(&path)).is_err());
        let socket = dir.path().join("socket");
        let _listener = std::os::unix::net::UnixListener::bind(&socket).unwrap();
        assert!(prepare(Some(&socket)).is_err());
        let (reader, _writer) = std::io::pipe().unwrap();
        let fifo = fs::File::from(std::os::fd::OwnedFd::from(reader))
            .metadata()
            .unwrap();
        assert!(validate_existing(&fifo, fifo.uid()).is_err());
    }

    #[test]
    fn identifies_symbolic_link_in_directory_chain() {
        let dir = tempfile::tempdir().unwrap();
        let link = dir.path().join("alias");
        symlink(dir.path(), &link).unwrap();
        let error = prepare(Some(&link.join("test.pid"))).unwrap_err();
        assert!(format!("{error:#}").contains("is a symbolic link"));
    }

    #[test]
    fn existing_writable_file_needs_only_searchable_parent() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("test.pid");
        fs::File::create(&path).unwrap();
        fs::set_permissions(dir.path(), fs::Permissions::from_mode(0o500)).unwrap();
        assert_eq!(prepare(Some(&path)).unwrap(), path);
        if dir.path().metadata().unwrap().uid() != 0 {
            assert!(prepare(Some(&dir.path().join("missing"))).is_err());
        }
        fs::set_permissions(dir.path(), fs::Permissions::from_mode(0o700)).unwrap();
    }

    #[test]
    fn rejects_shared_parent_before_creating_pid() {
        let legacy = Path::new("/tmp/agentsight.pid");
        if fs::metadata("/tmp").unwrap().mode() & 0o002 != 0 {
            let error = prepare(Some(legacy)).unwrap_err();
            assert!(format!("{error:#}").contains("untrusted PID directory /tmp"));
        }
        let dir = tempfile::tempdir().unwrap();
        fs::set_permissions(dir.path(), fs::Permissions::from_mode(0o777)).unwrap();
        let path = dir.path().join("test.pid");
        assert!(prepare(Some(&path)).is_err());
        assert!(!path.exists());
    }
}
