//! File access below a selected backing root. Only the trusted root may be a link.

use std::ffi::{CString, OsStr};
use std::fs::File;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Component, Path};

#[cfg(target_os = "linux")]
const DIRECTORY_FLAGS: i32 = libc::O_PATH | libc::O_DIRECTORY;
#[cfg(not(target_os = "linux"))]
const DIRECTORY_FLAGS: i32 = libc::O_RDONLY | libc::O_DIRECTORY;

/// A selected physical path, including the trusted root used to reach it.
#[derive(Clone, Copy)]
pub struct BackingPath<'a> {
    /// The mount's source, its pre-opened in-place fd alias, or a selected source root.
    root: &'a Path,
    /// The original spelling used by the store and transform cache.
    pub path: &'a Path,
}

impl<'a> BackingPath<'a> {
    /// Associate the selected path with the root from its mount or discovery configuration.
    pub fn new(root: &'a Path, path: &'a Path) -> Self {
        Self { root, path }
    }

    /// Open the leaf relative to pinned directories. Replacing any directory
    /// after its open cannot redirect the remaining walk.
    pub fn open(&self, flags: i32, mode: u32) -> io::Result<File> {
        let (dir, leaf) = self.open_parent()?;
        openat_leaf(&dir, leaf, flags, mode)
    }

    /// Pin the parent for operations on the leaf itself, including reading its link text.
    pub fn open_parent(&self) -> io::Result<(File, &'a OsStr)> {
        let relative = self
            .path
            .strip_prefix(self.root)
            .map_err(|_| io::Error::from_raw_os_error(libc::EXDEV))?;
        let mut components = relative.components();
        let Some(Component::Normal(leaf)) = components.next_back() else {
            return Err(io::Error::from_raw_os_error(libc::EINVAL));
        };
        let mut dir = File::options()
            .read(true)
            .custom_flags(DIRECTORY_FLAGS)
            .open(self.root)?;
        for component in components {
            let Component::Normal(name) = component else {
                return Err(io::Error::from_raw_os_error(libc::EINVAL));
            };
            dir = openat_leaf(&dir, name, DIRECTORY_FLAGS, 0)?;
        }
        Ok((dir, leaf))
    }

    /// Open a regular file without blocking on a FIFO before checking its type.
    pub fn open_regular_file(&self) -> io::Result<File> {
        let file = self.open(libc::O_RDONLY | libc::O_NONBLOCK, 0)?;
        if !file.metadata()?.is_file() {
            return Err(io::Error::from_raw_os_error(libc::ENOENT));
        }
        Ok(file)
    }
}

/// Open one basename under an already pinned directory without following a link.
pub fn openat_leaf(dir: &File, name: &OsStr, flags: i32, mode: u32) -> io::Result<File> {
    if Path::new(name).file_name() != Some(name) {
        return Err(io::Error::from_raw_os_error(libc::EINVAL));
    }
    let name =
        CString::new(name.as_bytes()).map_err(|_| io::Error::from_raw_os_error(libc::EINVAL))?;
    // SAFETY: the directory and nul-terminated basename are live through openat.
    let fd = unsafe {
        libc::openat(
            dir.as_raw_fd(),
            name.as_ptr(),
            flags | libc::O_CLOEXEC | libc::O_NOFOLLOW,
            mode as libc::c_uint,
        )
    };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: openat returned a fresh fd owned by this File.
    Ok(unsafe { File::from_raw_fd(fd) })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Read;
    use std::os::unix::fs::symlink;

    #[test]
    fn follows_a_configured_root_alias_and_pins_only_real_directories_below_it() {
        let tmp = tempfile::tempdir().unwrap();
        let source = tmp.path().join("source");
        let alias = tmp.path().join("selected");
        std::fs::create_dir_all(source.join("notes")).unwrap();
        symlink("source", &alias).unwrap();
        std::fs::write(source.join("notes/draft"), "local notes").unwrap();

        let path = alias.join("notes/draft");
        let selected = BackingPath::new(&alias, &path);
        let (dir, name) = selected.open_parent().unwrap();
        std::fs::rename(source.join("notes"), source.join("moved")).unwrap();
        symlink("moved", source.join("notes")).unwrap();

        let mut bytes = String::new();
        openat_leaf(&dir, name, libc::O_RDONLY, 0)
            .unwrap()
            .read_to_string(&mut bytes)
            .unwrap();
        assert_eq!(bytes, "local notes");
        assert!(matches!(
            selected.open(libc::O_RDONLY, 0).unwrap_err().raw_os_error(),
            Some(libc::ELOOP | libc::ENOTDIR)
        ));
        let unselected = tmp.path().join("other/draft");
        assert_eq!(
            BackingPath::new(&alias, &unselected)
                .open(libc::O_RDONLY, 0)
                .unwrap_err()
                .raw_os_error(),
            Some(libc::EXDEV)
        );
    }
}
