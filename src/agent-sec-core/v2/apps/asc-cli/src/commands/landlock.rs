//! CLI arguments for launching a program with Landlock.

use std::ffi::{OsStr, OsString};
use std::io;
use std::os::unix::fs::PermissionsExt as _;
use std::path::{Path, PathBuf};

use clap::Args;

/// Launch parameters for a static file access policy.
#[derive(Debug, Args)]
pub struct LandlockRun {
    /// Cedar policy text or a Cedar source envelope.
    ///
    /// Unenforceable file restrictions block launch by default.
    #[arg(long)]
    policy: PathBuf,
    /// Allow launch with unenforced Cedar file restrictions and report them on stderr.
    ///
    /// Broad read grants can remain active despite a descendant deny. Conflicting
    /// write or approval rules still withhold the affected grants when possible.
    #[arg(long)]
    best_effort: bool,
    /// Executable name or path, followed by its arguments.
    #[arg(trailing_var_arg = true, required = true, num_args = 1..)]
    command: Vec<OsString>,
}

impl LandlockRun {
    /// Installs the selected policy and replaces the launcher with the command.
    ///
    /// # Errors
    /// Returns an error if policy compilation, rule installation, or exec fails.
    pub fn run(&self) -> io::Result<u8> {
        let (program, args) = self
            .command
            .split_first()
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "missing command"))?;
        let executable = resolve_executable(program)?;
        let launch = if self.best_effort {
            asc_landlock::exec_best_effort
        } else {
            asc_landlock::exec
        };
        launch(&self.policy, &executable, program, args)
            .map(|never| match never {})
            .map_err(io::Error::other)
    }
}

fn resolve_executable(program: &OsStr) -> io::Result<PathBuf> {
    let path = Path::new(program);
    if program.as_encoded_bytes().contains(&b'/') {
        return std::fs::canonicalize(path);
    }
    let search_path = std::env::var_os("PATH").unwrap_or_default();
    std::env::split_paths(&search_path)
        .map(|directory| directory.join(path))
        .find(|candidate| {
            candidate.metadata().is_ok_and(|metadata| {
                metadata.is_file() && metadata.permissions().mode() & 0o111 != 0
            })
        })
        .ok_or_else(|| io::Error::new(io::ErrorKind::NotFound, "launch executable is not on PATH"))?
        .canonicalize()
}
