//! Launch one explicit local server per independent mcpfs tool mount.

use std::error::Error;
use std::fs;
use std::os::unix::fs::DirBuilderExt;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::Command;

use skillfs_core::plugin::load_stdio_command;

#[derive(clap::Args)]
pub(super) struct Server {
    /// Trusted package root containing plugin.json and mcp.json
    package: PathBuf,

    /// Exact name of a local stdio entry in mcpServers
    server: String,

    /// Persistent writable directory dedicated to this package
    #[arg(long, value_name = "DIR")]
    data_dir: PathBuf,
}

impl Server {
    pub(super) fn mount(self, mountpoint: &Path) -> Result<(), Box<dyn Error>> {
        let package = self
            .package
            .canonicalize()
            .map_err(|e| format!("cannot resolve package {:?}: {e}", self.package))?;
        let target = mountpoint
            .canonicalize()
            .map_err(|e| format!("cannot resolve tool mountpoint {mountpoint:?}: {e}"))?;
        let data = crate::mount_file::resolve_mountpoint(&std::path::absolute(&self.data_dir)?)?;
        for (a, b) in [(&package, &data), (&package, &target), (&data, &target)] {
            if a.starts_with(b) || b.starts_with(a) {
                return Err(format!(
                    "package, data and tool directories must be separate: {a:?} overlaps {b:?}"
                )
                .into());
            }
        }
        if fs::read_dir(&target)?.next().transpose()?.is_some() {
            return Err(format!("tool mountpoint {target:?} must be empty").into());
        }

        // mcpfs inherits the operator's PATH and working directory. Apply the
        // plugin's environment only on its stdio pipes, never to the FUSE host.
        let error = Command::new("mcpfs-fusefs")
            .args(["mount", "stdio://"])
            .arg(target)
            .arg("--")
            .arg(std::env::current_exe()?)
            .args(["tools-stdio", "--data-dir"])
            .arg(data)
            .arg("--")
            .arg(package)
            .arg(self.server)
            .exec();
        Err(format!("cannot start mcpfs-fusefs from PATH: {error}").into())
    }

    pub(super) fn exec_stdio(mut self) -> Result<(), Box<dyn Error>> {
        self.data_dir = std::path::absolute(&self.data_dir)?;
        let mut command = load_stdio_command(&self.package, &self.server, &self.data_dir)
            .ok_or_else(|| {
                format!(
                    "no usable stdio server {:?} in {:?}. Check --data-dir and run skillfs validate --package {:?}",
                    self.server, self.package, self.package
                )
            })?;
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(&self.data_dir)
            .map_err(|e| format!("cannot create data directory {:?}: {e}", self.data_dir))?;
        // Creating an existing directory also succeeds on a read-only mount.
        let path = std::ffi::CString::new(self.data_dir.as_os_str().as_encoded_bytes())?;
        // SAFETY: path is a live, NUL-terminated Unix path for the duration of the call.
        if unsafe {
            libc::faccessat(
                libc::AT_FDCWD,
                path.as_ptr(),
                libc::W_OK | libc::X_OK,
                libc::AT_EACCESS,
            )
        } != 0
        {
            return Err(format!(
                "cannot write to --data-dir {:?}: {}",
                self.data_dir,
                std::io::Error::last_os_error()
            )
            .into());
        }
        let error = command.exec();
        Err(format!(
            "cannot start server {:?} (check command and cwd): {error}",
            self.server
        )
        .into())
    }
}
