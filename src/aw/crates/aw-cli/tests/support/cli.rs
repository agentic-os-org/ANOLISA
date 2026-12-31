//! CLI fixtures for tests that require private configuration files.

use std::{fs, os::unix::fs::PermissionsExt, path::Path, process::Command};

pub const AW: &str = env!("CARGO_BIN_EXE_aw");

pub fn aw() -> Command {
    Command::new(AW)
}

pub fn private_dir() -> tempfile::TempDir {
    let directory = tempfile::tempdir().unwrap();
    fs::set_permissions(directory.path(), fs::Permissions::from_mode(0o700)).unwrap();
    directory
}

pub fn write_private(path: &Path, bytes: impl AsRef<[u8]>) {
    fs::write(path, bytes).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o600)).unwrap();
}
