//! Distribution contracts carried by a binary self-update archive.
//!
//! The prebuilt archive ships `share/anolisa/components/<name>/component.toml`
//! beside the CLI, and the installer copies them into `<prefix>/share/anolisa`.
//! RPM install and adopt read those contracts, so a binary update installs the
//! archive's copies together with the programs and restores the previous ones
//! when the program swap fails.

use std::fs::{self, File, OpenOptions};
use std::io::{self, BufReader, Read, Write};
use std::path::{Component, Path, PathBuf};

use flate2::read::GzDecoder;
use tar::Archive;

#[cfg(unix)]
use super::apply_original_ownership;
use super::{SelfUpdateError, backup_path, rename_or_copy, staging_path};

/// Contracts are small TOML files; anything larger is not a contract.
const MAX_CONTRACT_BYTES: u64 = 1024 * 1024;

/// Archive directory that holds one sub-directory per component.
const CONTRACT_DIR: [&str; 3] = ["share", "anolisa", "components"];

/// File name of a component contract inside its directory.
const CONTRACT_FILE: &str = "component.toml";

/// Names tried for one staging or backup file before giving up.
const MAX_TEMP_NAMES: usize = 100;

/// Refuses a contract path the updater must not overwrite.
///
/// Called with the component name and the installed contract path before any
/// installed file changes. Returning `Err` aborts the update with that reason.
pub type ContractCheck<'a> = dyn Fn(&str, &Path) -> Result<(), String> + 'a;

/// One contract read from the verified archive.
#[derive(Debug, PartialEq, Eq)]
pub(super) struct ArchiveContract {
    pub(super) component: String,
    pub(super) content: Vec<u8>,
}

/// Read every `share/anolisa/components/<name>/component.toml` entry.
///
/// Other entries are ignored. An archive without contracts (a legacy or
/// CLI-only release) yields an empty list, which leaves installed contracts
/// untouched.
pub(super) fn read_archive_contracts(
    archive_file: &Path,
) -> Result<Vec<ArchiveContract>, SelfUpdateError> {
    let file = File::open(archive_file).map_err(|source| SelfUpdateError::Io {
        path: archive_file.to_path_buf(),
        source,
    })?;
    let mut tar = Archive::new(GzDecoder::new(BufReader::new(file)));
    let mut contracts: Vec<ArchiveContract> = Vec::new();
    for entry in tar
        .entries()
        .map_err(|e| extract_failed(format!("cannot read tar entries: {e}")))?
    {
        let entry = entry.map_err(|e| extract_failed(format!("corrupt tar entry: {e}")))?;
        let path = entry
            .path()
            .map_err(|e| extract_failed(format!("invalid entry path: {e}")))?
            .into_owned();
        let Some(component) = contract_component(&path) else {
            continue;
        };
        if !entry.header().entry_type().is_file() {
            return Err(extract_failed(format!(
                "archive entry {} must be a regular file",
                path.display()
            )));
        }
        if contracts.iter().any(|c| c.component == component) {
            return Err(extract_failed(format!(
                "archive contains duplicate {component} contracts"
            )));
        }
        let mut content = Vec::new();
        entry
            .take(MAX_CONTRACT_BYTES + 1)
            .read_to_end(&mut content)
            .map_err(|e| extract_failed(format!("cannot read {}: {e}", path.display())))?;
        if content.len() as u64 > MAX_CONTRACT_BYTES {
            return Err(extract_failed(format!(
                "contract {} exceeds limit {MAX_CONTRACT_BYTES}",
                path.display()
            )));
        }
        contracts.push(ArchiveContract { component, content });
    }
    Ok(contracts)
}

/// Return the component name when `path` is a contract entry.
///
/// A leading `./` is accepted because the packer archives its staging tree
/// as `.`. Absolute paths, `..` and names that are not a plain lowercase
/// component identifier never match, so an entry cannot write elsewhere.
fn contract_component(path: &Path) -> Option<String> {
    let mut parts = Vec::new();
    for part in path.components() {
        match part {
            Component::CurDir if parts.is_empty() => {}
            Component::Normal(name) => parts.push(name.to_str()?),
            _ => return None,
        }
    }
    let [a, b, c, component, file] = parts.as_slice() else {
        return None;
    };
    ([*a, *b, *c] == CONTRACT_DIR && *file == CONTRACT_FILE && is_component_name(component))
        .then(|| (*component).to_string())
}

fn is_component_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 64
        && name.starts_with(|c: char| c.is_ascii_lowercase() || c.is_ascii_digit())
        && name
            .chars()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-')
}

/// The `<prefix>` above the CLI's `bin/` directory.
///
/// The quickstart installer lays the CLI at `<prefix>/bin/anolisa` and the
/// contracts at `<prefix>/share/anolisa/components`, the sibling the CLI reads
/// at run time. `current_exe` is canonical, so the prefix has no symlinks.
pub(super) fn install_prefix(current_exe: &Path) -> Option<&Path> {
    current_exe.parent()?.parent()
}

#[derive(Debug)]
struct StagedContract {
    target: PathBuf,
    staging: PathBuf,
    /// The installed contract this update replaces, if there is one.
    installed: Option<fs::Metadata>,
    /// Set once this update has created its backup.
    backup: Option<PathBuf>,
    committed: bool,
}

/// Contracts written beside their targets, ready to be swapped in.
///
/// Only files this update created are ever removed. A file already using a
/// staging or backup name, such as the recovery copy of an earlier failed
/// rollback, stays in place and this update picks the next free name.
#[derive(Debug, Default)]
pub(super) struct ContractUpdate {
    staged: Vec<StagedContract>,
    created_dirs: Vec<PathBuf>,
    keep_backups: bool,
}

impl ContractUpdate {
    /// Check and stage `contracts` under `prefix` without changing any
    /// installed contract.
    ///
    /// As in the quickstart installer, missing directories are created and
    /// no directory or contract on the way may be a symlink. A replaced
    /// contract keeps its owner and mode. A new contract gets mode 0644 and
    /// the CLI's owner, and a new directory gets 0755, the modes the installer
    /// uses. On error everything staged so far is removed.
    pub(super) fn stage(
        prefix: &Path,
        contracts: Vec<ArchiveContract>,
        cli_meta: &fs::Metadata,
        check: &ContractCheck<'_>,
    ) -> Result<Self, SelfUpdateError> {
        let mut update = Self::default();
        let result = contracts
            .into_iter()
            .try_for_each(|contract| update.stage_one(prefix, contract, cli_meta, check));
        if let Err(error) = result {
            update.discard();
            return Err(error);
        }
        Ok(update)
    }

    fn stage_one(
        &mut self,
        prefix: &Path,
        contract: ArchiveContract,
        cli_meta: &fs::Metadata,
        check: &ContractCheck<'_>,
    ) -> Result<(), SelfUpdateError> {
        let mut dirs = Vec::new();
        let mut dir = prefix.to_path_buf();
        for part in CONTRACT_DIR
            .iter()
            .copied()
            .chain([contract.component.as_str()])
        {
            dir.push(part);
            dirs.push(dir.clone());
        }
        let target = dir.join(CONTRACT_FILE);
        check(&contract.component, &target).map_err(|reason| SelfUpdateError::ContractRefused {
            path: target.clone(),
            reason,
        })?;
        let installed = match fs::symlink_metadata(&target) {
            Ok(meta) if meta.is_file() => Some(meta),
            Ok(_) => {
                return Err(SelfUpdateError::ContractRefused {
                    path: target,
                    reason: "the installed contract is not a regular file".to_string(),
                });
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => None,
            Err(source) => {
                return Err(SelfUpdateError::Io {
                    path: target,
                    source,
                });
            }
        };
        for path in &dirs {
            self.create_dir(path, cli_meta)?;
        }
        let (staging, mut file) =
            create_at_free_name(&staging_path(&target), create_new).map_err(|source| {
                SelfUpdateError::Io {
                    path: staging_path(&target),
                    source,
                }
            })?;
        // Recorded before it is written, so a failed write is cleaned up too.
        self.staged.push(StagedContract {
            target,
            staging: staging.clone(),
            installed: installed.clone(),
            backup: None,
            committed: false,
        });
        file.write_all(&contract.content)
            .map_err(|source| SelfUpdateError::Io {
                path: staging.clone(),
                source,
            })?;
        set_owner_and_mode(
            &staging,
            installed.as_ref().unwrap_or(cli_meta),
            installed.is_none(),
        )
    }

    fn create_dir(&mut self, path: &Path, cli_meta: &fs::Metadata) -> Result<(), SelfUpdateError> {
        match fs::create_dir(path) {
            Ok(()) => {
                self.created_dirs.push(path.to_path_buf());
                set_dir_owner_and_mode(path, cli_meta)
            }
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {
                match fs::symlink_metadata(path) {
                    Ok(meta) if meta.is_dir() => Ok(()),
                    _ => Err(SelfUpdateError::ContractRefused {
                        path: path.to_path_buf(),
                        reason: "the contract directory is not a real directory".to_string(),
                    }),
                }
            }
            Err(source) => Err(SelfUpdateError::Io {
                path: path.to_path_buf(),
                source,
            }),
        }
    }

    /// Swap every staged contract in. On error the contracts already
    /// swapped are restored before returning.
    pub(super) fn commit(&mut self) -> Result<(), SelfUpdateError> {
        for index in 0..self.staged.len() {
            if let Err(error) = self.commit_one(index) {
                self.roll_back()?;
                return Err(error);
            }
        }
        Ok(())
    }

    fn commit_one(&mut self, index: usize) -> Result<(), SelfUpdateError> {
        let staged = &mut self.staged[index];
        if let Some(installed) = &staged.installed {
            let backup = backup_path(&staged.target);
            let failed = |source| SelfUpdateError::BackupFailed {
                path: backup.clone(),
                source,
            };
            let linked = create_at_free_name(&backup, |name| fs::hard_link(&staged.target, name));
            if let Ok((name, ())) = linked {
                staged.backup = Some(name);
            } else {
                // Some filesystems do not support hard links; copy instead.
                let content = fs::read(&staged.target).map_err(failed)?;
                let (name, mut file) = create_at_free_name(&backup, create_new).map_err(failed)?;
                staged.backup = Some(name.clone());
                file.write_all(&content).map_err(failed)?;
                set_owner_and_mode(&name, installed, false)?;
            }
        }
        rename_or_copy(&staged.staging, &staged.target)?;
        staged.committed = true;
        Ok(())
    }

    /// Restore the contracts present before [`commit`](Self::commit).
    ///
    /// When a restore fails, the backups stay on disk as the recovery copy.
    pub(super) fn roll_back(&mut self) -> Result<(), SelfUpdateError> {
        for staged in self.staged.iter_mut().rev().filter(|s| s.committed) {
            let restored = if let Some(backup) = &staged.backup {
                rename_or_copy(backup, &staged.target)
            } else {
                fs::remove_file(&staged.target).map_err(|source| SelfUpdateError::Io {
                    path: staged.target.clone(),
                    source,
                })
            };
            if let Err(error) = restored {
                self.keep_backups = true;
                return Err(SelfUpdateError::RollbackFailed {
                    path: staged.target.clone(),
                    source: io::Error::other(error.to_string()),
                });
            }
            staged.committed = false;
            staged.backup = None;
        }
        Ok(())
    }

    /// Remove staging files, backups and directories this update created.
    /// Backups survive when a rollback failed.
    pub(super) fn discard(&mut self) {
        for staged in &self.staged {
            // A committed staging file was renamed away; its name is free for
            // others again.
            if !staged.committed {
                let _ = fs::remove_file(&staged.staging);
            }
            if let Some(backup) = staged.backup.as_ref().filter(|_| !self.keep_backups) {
                let _ = fs::remove_file(backup);
            }
        }
        // Only empty directories go; a committed contract keeps its parent.
        for dir in self.created_dirs.iter().rev() {
            let _ = fs::remove_dir(dir);
        }
        self.staged.clear();
        self.created_dirs.clear();
    }

    /// Drop the backups once the whole update succeeded.
    pub(super) fn finish(mut self) {
        self.created_dirs.clear();
        self.discard();
    }
}

/// Run `create` on `path`, then on `path.1`, `path.2` and so on, until it does
/// not fail because the name is taken. `create` must never replace a file.
fn create_at_free_name<T>(
    path: &Path,
    create: impl Fn(&Path) -> io::Result<T>,
) -> io::Result<(PathBuf, T)> {
    let mut name = path.to_path_buf();
    for suffix in 1..=MAX_TEMP_NAMES {
        match create(&name) {
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {
                let mut next = path.as_os_str().to_os_string();
                next.push(format!(".{suffix}"));
                name = PathBuf::from(next);
            }
            result => return result.map(|created| (name, created)),
        }
    }
    Err(io::Error::new(
        io::ErrorKind::AlreadyExists,
        format!("{MAX_TEMP_NAMES} earlier files use this name; remove the ones you do not need"),
    ))
}

fn create_new(path: &Path) -> io::Result<File> {
    let mut opts = OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.custom_flags(nix::libc::O_NOFOLLOW);
    }
    opts.open(path)
}

#[cfg(unix)]
fn set_owner_and_mode(
    path: &Path,
    source: &fs::Metadata,
    new: bool,
) -> Result<(), SelfUpdateError> {
    use std::os::unix::fs::PermissionsExt;
    apply_original_ownership(path, source);
    let mode = if new {
        0o644
    } else {
        source.permissions().mode() & 0o7777
    };
    fs::set_permissions(path, fs::Permissions::from_mode(mode)).map_err(|source| {
        SelfUpdateError::Io {
            path: path.to_path_buf(),
            source,
        }
    })
}

#[cfg(not(unix))]
fn set_owner_and_mode(_: &Path, _: &fs::Metadata, _: bool) -> Result<(), SelfUpdateError> {
    Ok(())
}

#[cfg(unix)]
fn set_dir_owner_and_mode(path: &Path, cli_meta: &fs::Metadata) -> Result<(), SelfUpdateError> {
    use std::os::unix::fs::PermissionsExt;
    apply_original_ownership(path, cli_meta);
    fs::set_permissions(path, fs::Permissions::from_mode(0o755)).map_err(|source| {
        SelfUpdateError::Io {
            path: path.to_path_buf(),
            source,
        }
    })
}

#[cfg(not(unix))]
fn set_dir_owner_and_mode(_: &Path, _: &fs::Metadata) -> Result<(), SelfUpdateError> {
    Ok(())
}

fn extract_failed(reason: String) -> SelfUpdateError {
    SelfUpdateError::ExtractFailed { reason }
}

#[cfg(all(test, unix))]
mod tests;
