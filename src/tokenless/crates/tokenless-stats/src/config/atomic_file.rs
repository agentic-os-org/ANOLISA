//! Private staging for complete configuration-file replacements.

use std::fs::{self, File, OpenOptions};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

const MAX_SYMLINKS: usize = 40;
const MAX_STAGE_ATTEMPTS: usize = 128;
static NEXT_STAGE: AtomicU64 = AtomicU64::new(0);

/// Replace a configuration only after its private staged contents are synced.
pub(super) fn write(path: &Path, contents: &[u8]) -> io::Result<()> {
    let target = resolve_target(path)?;
    validate_target(&target)?;
    let (stage, mut file) = StagedFile::create(&target)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;

        file.set_permissions(fs::Permissions::from_mode(0o600))?;
    }
    let written = file.write_all(contents).and_then(|()| file.sync_all());
    // Close before either cleanup or replacement, including on Windows.
    drop(file);
    written?;
    stage.replace(&target)
}

fn resolve_target(path: &Path) -> io::Result<PathBuf> {
    let mut target = path.to_path_buf();
    let mut symlinks = 0;
    loop {
        match fs::symlink_metadata(&target) {
            Ok(metadata) if metadata.file_type().is_symlink() => {
                if symlinks == MAX_SYMLINKS {
                    return Err(io::Error::other("too many configuration symbolic links"));
                }
                symlinks += 1;
                let link = fs::read_link(&target)?;
                target = if link.is_absolute() {
                    link
                } else {
                    target.parent().unwrap_or_else(|| Path::new(".")).join(link)
                };
            }
            Ok(_) => return Ok(target),
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(target),
            Err(error) => return Err(error),
        }
    }
}

fn validate_target(path: &Path) -> io::Result<()> {
    let metadata = match fs::metadata(path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error),
    };
    if !metadata.is_file() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "configuration target is not a regular file",
        ));
    }
    // Replacing a directory entry must not bypass the original file's write policy.
    let file = OpenOptions::new().write(true).truncate(false).open(path)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;

        if file.metadata()?.nlink() > 1 {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                "refusing to replace hard-linked configuration",
            ));
        }
    }
    drop(file);
    Ok(())
}

struct StagedFile {
    path: PathBuf,
    pending: bool,
}

impl StagedFile {
    fn create(target: &Path) -> io::Result<(Self, File)> {
        let parent = target.parent().unwrap_or_else(|| Path::new("."));
        for _ in 0..MAX_STAGE_ATTEMPTS {
            let sequence = NEXT_STAGE.fetch_add(1, Ordering::Relaxed);
            let name = format!(".tokenless-config-{}-{sequence}.tmp", std::process::id());
            // A dangling config symlink may name the stage itself, even on a
            // filesystem that ignores ASCII case.
            if target.file_name().is_some_and(|target| {
                target
                    .as_encoded_bytes()
                    .eq_ignore_ascii_case(name.as_bytes())
            }) {
                continue;
            }
            let path = parent.join(name);
            let mut options = OpenOptions::new();
            options.write(true).create_new(true);
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;

                options.mode(0o600);
            }
            match options.open(&path) {
                Ok(file) => {
                    return Ok((
                        Self {
                            path,
                            pending: true,
                        },
                        file,
                    ));
                }
                Err(error) if error.kind() == io::ErrorKind::AlreadyExists => continue,
                Err(error) => return Err(error),
            }
        }
        Err(io::Error::new(
            io::ErrorKind::AlreadyExists,
            "cannot create a unique configuration staging file",
        ))
    }

    fn replace(mut self, target: &Path) -> io::Result<()> {
        fs::rename(&self.path, target)?;
        self.pending = false;
        Ok(())
    }
}

impl Drop for StagedFile {
    fn drop(&mut self) {
        if self.pending {
            let _ = fs::remove_file(&self.path);
        }
    }
}
