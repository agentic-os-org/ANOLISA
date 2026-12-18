//! Path validation for Tokenless SQLite state.
//!
//! Directory-level relocation may target any absolute filesystem location,
//! while file-level overrides remain confined to explicitly trusted roots.

use std::ffi::OsString;
use std::path::{Component, Path, PathBuf};

use thiserror::Error;

/// Failure returned when a Tokenless state path violates the path policy.
#[derive(Debug, Error)]
#[non_exhaustive]
pub enum PathPolicyError {
    /// No passwd-backed home is available for the default data directory.
    #[error("no trusted home directory available and TOKENLESS_DATA_DIR is not set")]
    MissingDefaultHome,
    /// The configured path is relative.
    #[error("path '{path}' is not absolute")]
    NotAbsolute {
        /// Rejected path.
        path: PathBuf,
    },
    /// The configured path contains a parent-directory component.
    #[error("path '{path}' contains parent traversal")]
    ParentTraversal {
        /// Rejected path.
        path: PathBuf,
    },
    /// The filesystem root cannot be used as the Tokenless data directory.
    #[error("path '{path}' cannot be used as the data directory")]
    RootDataDirectory {
        /// Rejected path.
        path: PathBuf,
    },
    /// The data-directory path resolves to a non-directory.
    #[error("path '{path}' is not a directory")]
    NotDirectory {
        /// Rejected path.
        path: PathBuf,
    },
    /// A database path resolves to a non-regular file.
    #[error("path '{path}' is not a regular file")]
    NotRegularFile {
        /// Rejected path.
        path: PathBuf,
    },
    /// A database override names a symbolic link instead of a database file.
    #[error("database path '{path}' is a symbolic link")]
    DatabaseSymlink {
        /// Rejected path.
        path: PathBuf,
    },
    /// An existing path component could not be resolved.
    #[error("path '{path}' cannot be resolved: {source}")]
    CannotResolve {
        /// Path being resolved.
        path: PathBuf,
        /// Filesystem error returned while resolving the path.
        #[source]
        source: std::io::Error,
    },
    /// No trusted root is available for a file-level database override.
    #[error("no trusted root is available for database path '{path}'")]
    NoTrustedRoot {
        /// Rejected database path.
        path: PathBuf,
    },
    /// A file-level override escapes both the real home and selected data directory.
    #[error("database path '{path}' is outside the trusted home and data directory")]
    OutsideTrustedRoots {
        /// Rejected database path.
        path: PathBuf,
    },
}

/// Create a Tokenless state directory with private permissions when supported.
///
/// Existing directories retain their permissions. On Unix, every directory
/// created by this call uses mode `0700`; other platforms use the standard
/// recursive directory creation behavior.
///
/// # Errors
///
/// Returns the filesystem error raised while creating the directory tree.
pub fn ensure_state_dir(path: &Path) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;

        let mut builder = std::fs::DirBuilder::new();
        builder.recursive(true).mode(0o700);
        builder.create(path)
    }
    #[cfg(not(unix))]
    {
        std::fs::create_dir_all(path)
    }
}

/// Pre-create a Tokenless SQLite database file with owner-only (`0600`)
/// permissions on Unix before SQLite opens it, and tighten permissions on any
/// pre-existing database file and SQLite sidecars (`-wal`, `-shm`, `-journal`).
///
/// Running before `Connection::open` ensures SQLite derives `0600` for newly
/// created `-journal`, `-wal`, and `-shm` sidecars rather than inheriting a
/// permissive `0644` mode. Existing sidecars are verified and tightened first
/// so an unsecured sidecar stops the write before creating or opening the main
/// database. New files are created atomically with `O_CREAT | O_EXCL`
/// (`create_new`) and mode `0o600`, eliminating both a world-readable creation
/// window under permissive umasks and symlink creation races. Existing files
/// are validated with `symlink_metadata`, restricted with `set_permissions`
/// (rather than opened and closed, preserving in-process POSIX `fcntl` SQLite
/// locks), and checked for `(dev, ino)` stability; this assumes the containing
/// state directory is owner-only writable (`ensure_state_dir` creates new
/// directories `0700` while preserving existing owner-owned modes such as
/// `0755`). On non-Unix platforms this is a no-op.
///
/// # Errors
///
/// Returns any filesystem error raised while creating, inspecting, or
/// restricting the database file or an existing sidecar (failing closed when
/// group/other permission bits remain exposed), or
/// [`std::io::ErrorKind::InvalidInput`] if the database file or an existing
/// sidecar is a symbolic link, a non-regular file, or is replaced during
/// tightening.
pub fn ensure_private_database_file(path: &Path) -> std::io::Result<()> {
    prepare_private_database_file(path, true)
}

/// Apply the writer policy without creating a missing file when reopening a database.
pub(crate) fn prepare_private_database_file(path: &Path, create: bool) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        use std::fs::OpenOptions;
        use std::os::unix::fs::OpenOptionsExt;
        use std::os::unix::fs::PermissionsExt;

        if !create {
            restrict_existing_file(path, "database", false, set_file_mode_0600)?;
            return restrict_database_sidecars(path);
        }
        restrict_database_sidecars(path)?;

        match OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(path)
        {
            Ok(file) => {
                let mode = file.metadata()?.permissions().mode() & 0o7777;
                if mode != 0o600 {
                    apply_owner_only_fd(&file, path, mode)?;
                }
            }
            // Defensive fallback alongside AlreadyExists: some filesystems or
            // platforms report EACCES before EEXIST for O_CREAT|O_EXCL in a
            // non-writable directory even when the database file already exists.
            Err(error)
                if error.kind() == std::io::ErrorKind::AlreadyExists
                    || (error.kind() == std::io::ErrorKind::PermissionDenied
                        && std::fs::symlink_metadata(path).is_ok()) =>
            {
                restrict_existing_file(path, "database", false, set_file_mode_0600)?;
            }
            Err(error) => return Err(error),
        }
        Ok(())
    }
    #[cfg(not(unix))]
    {
        let _ = (path, create);
        Ok(())
    }
}

/// Restrict permissions on any existing SQLite sidecar files (`-wal`, `-shm`,
/// `-journal`) adjacent to `db_path` to owner-only (`0600`) on Unix.
///
/// Absent sidecars are benign and ignored without creating files. Existing
/// sidecars are validated with `symlink_metadata`, restricted with
/// `set_permissions` without opening file descriptors (preserving in-process
/// POSIX `fcntl` locks held by SQLite), and checked for `(dev, ino)`
/// stability. On non-Unix platforms this is a no-op.
///
/// # Errors
///
/// Returns any filesystem error raised while inspecting or restricting an
/// existing sidecar (failing closed when group/other permission bits remain
/// exposed), or [`std::io::ErrorKind::InvalidInput`] if an existing sidecar is
/// a symbolic link, a non-regular file, or is replaced during tightening.
pub fn restrict_database_sidecars(db_path: &Path) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        restrict_database_sidecars_with(db_path, set_file_mode_0600)
    }
    #[cfg(not(unix))]
    {
        let _ = db_path;
        Ok(())
    }
}

#[cfg(unix)]
fn set_file_mode_0600(path: &Path) -> std::io::Result<()> {
    use std::os::unix::fs::PermissionsExt;

    std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600))
}

#[cfg(unix)]
fn restrict_database_sidecars_with(
    db_path: &Path,
    mut set_mode: impl FnMut(&Path) -> std::io::Result<()>,
) -> std::io::Result<()> {
    for suffix in ["-wal", "-shm", "-journal"] {
        let mut sidecar = OsString::from(db_path.as_os_str());
        sidecar.push(suffix);
        let sidecar_path = Path::new(&sidecar);
        restrict_existing_file(sidecar_path, "database sidecar", true, &mut set_mode)?;
    }
    Ok(())
}

#[cfg(unix)]
fn should_tolerate_chmod_error(mode: u32, kind: std::io::ErrorKind) -> bool {
    mode & 0o077 == 0
        && matches!(
            kind,
            std::io::ErrorKind::PermissionDenied | std::io::ErrorKind::Unsupported
        )
}

#[cfg(unix)]
fn apply_owner_only_fd(file: &std::fs::File, path: &Path, mode: u32) -> std::io::Result<()> {
    use std::os::unix::fs::PermissionsExt;

    if let Err(error) = file.set_permissions(std::fs::Permissions::from_mode(0o600)) {
        if should_tolerate_chmod_error(mode, error.kind()) {
            return Ok(());
        }
        return Err(std::io::Error::new(
            error.kind(),
            format!(
                "cannot restrict database '{}' to 0600: {error}",
                path.display()
            ),
        ));
    }
    Ok(())
}

#[cfg(unix)]
fn restrict_existing_file(
    path: &Path,
    label: &str,
    allow_missing: bool,
    mut set_mode: impl FnMut(&Path) -> std::io::Result<()>,
) -> std::io::Result<()> {
    use std::os::unix::fs::MetadataExt;
    use std::os::unix::fs::PermissionsExt;

    let metadata = match std::fs::symlink_metadata(path) {
        Ok(metadata) => metadata,
        Err(error) if allow_missing && error.kind() == std::io::ErrorKind::NotFound => {
            return Ok(());
        }
        Err(error) => {
            return Err(std::io::Error::new(
                error.kind(),
                format!("cannot inspect {label} '{}': {error}", path.display()),
            ));
        }
    };
    if metadata.file_type().is_symlink() {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            format!("{label} '{}' is a symbolic link", path.display()),
        ));
    }
    if !metadata.is_file() {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            format!("{label} '{}' is not a regular file", path.display()),
        ));
    }
    let mode = metadata.permissions().mode() & 0o7777;
    if mode == 0o600 {
        return Ok(());
    }
    if let Err(error) = set_mode(path) {
        if allow_missing && error.kind() == std::io::ErrorKind::NotFound {
            return Ok(());
        }
        // Fail closed when group/other bits remain exposed; when no non-owner
        // bits are set, tolerate EPERM/ENOTSUP (for example on restricted
        // filesystems or special-bit-only modes).
        if should_tolerate_chmod_error(mode, error.kind()) {
            return Ok(());
        }
        return Err(std::io::Error::new(
            error.kind(),
            format!(
                "cannot restrict {label} '{}' to 0600: {error}",
                path.display()
            ),
        ));
    }
    let after = match std::fs::symlink_metadata(path) {
        Ok(after) => after,
        Err(error) if allow_missing && error.kind() == std::io::ErrorKind::NotFound => {
            return Ok(());
        }
        Err(error) => return Err(error),
    };
    if after.dev() != metadata.dev() || after.ino() != metadata.ino() {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            format!(
                "{label} '{}' changed while restricting permissions",
                path.display()
            ),
        ));
    }
    Ok(())
}

/// Resolve the Tokenless data directory.
///
/// A non-empty override may point anywhere on the filesystem, subject to
/// absolute-path, traversal, and directory-type checks. Without an override,
/// the default remains `.tokenless` beneath the passwd-backed home.
///
/// # Errors
///
/// Returns [`PathPolicyError`] when the override is unsafe or unusable, or
/// when neither an override nor a trusted default home is available.
pub fn resolve_data_dir(
    home: Option<&Path>,
    override_path: Option<&str>,
) -> Result<PathBuf, PathPolicyError> {
    if let Some(path) = override_path.filter(|path| !path.is_empty()) {
        return validate_data_dir(Path::new(path));
    }

    let home = home
        .filter(|path| !path.as_os_str().is_empty())
        .ok_or(PathPolicyError::MissingDefaultHome)?;
    validate_data_dir(&home.join(".tokenless"))
}

/// Validate and normalize a directory-level Tokenless state override.
///
/// Unlike file-level overrides, the directory is not confined to the user's
/// home. Existing symlink prefixes are canonicalized before the path is used.
///
/// # Errors
///
/// Returns [`PathPolicyError`] for relative paths, parent traversal, the
/// filesystem root, non-directory targets, or unresolvable components.
pub fn validate_data_dir(path: &Path) -> Result<PathBuf, PathPolicyError> {
    validate_absolute_syntax(path)?;
    let normalized = normalize_with_existing_ancestor(path)?;
    if normalized.parent().is_none() {
        return Err(PathPolicyError::RootDataDirectory {
            path: path.to_path_buf(),
        });
    }

    match std::fs::metadata(path) {
        Ok(metadata) if !metadata.is_dir() => Err(PathPolicyError::NotDirectory {
            path: path.to_path_buf(),
        }),
        Ok(_) => Ok(normalized),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(normalized),
        Err(source) => Err(PathPolicyError::CannotResolve {
            path: path.to_path_buf(),
            source,
        }),
    }
}

/// Validate a database file against the real home and selected data directory.
///
/// Each supplied root is normalized before comparison. Existing database
/// files must be regular files and may not be symbolic links.
///
/// # Errors
///
/// Returns [`PathPolicyError`] when the database path is malformed, cannot be
/// resolved, names an unsafe file type, or lies outside every trusted root.
pub fn validate_database_path(
    path: &Path,
    trusted_roots: &[&Path],
) -> Result<PathBuf, PathPolicyError> {
    validate_absolute_syntax(path)?;

    match std::fs::symlink_metadata(path) {
        Ok(metadata) if metadata.file_type().is_symlink() => {
            return Err(PathPolicyError::DatabaseSymlink {
                path: path.to_path_buf(),
            });
        }
        Ok(metadata) if !metadata.is_file() => {
            return Err(PathPolicyError::NotRegularFile {
                path: path.to_path_buf(),
            });
        }
        Ok(_) => {}
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
        Err(source) => {
            return Err(PathPolicyError::CannotResolve {
                path: path.to_path_buf(),
                source,
            });
        }
    }

    let normalized = normalize_with_existing_ancestor(path)?;
    let mut normalized_roots = Vec::with_capacity(trusted_roots.len());
    for root in trusted_roots
        .iter()
        .filter(|root| !root.as_os_str().is_empty())
    {
        let normalized_root = normalize_with_existing_ancestor(root)?;
        if normalized_root.parent().is_some() {
            normalized_roots.push(normalized_root);
        }
    }
    if normalized_roots.is_empty() {
        return Err(PathPolicyError::NoTrustedRoot {
            path: path.to_path_buf(),
        });
    }
    if normalized_roots
        .iter()
        .any(|root| normalized.starts_with(root))
    {
        Ok(normalized)
    } else {
        Err(PathPolicyError::OutsideTrustedRoots {
            path: path.to_path_buf(),
        })
    }
}

fn validate_absolute_syntax(path: &Path) -> Result<(), PathPolicyError> {
    if !path.is_absolute() {
        return Err(PathPolicyError::NotAbsolute {
            path: path.to_path_buf(),
        });
    }
    if path
        .components()
        .any(|component| matches!(component, Component::ParentDir))
    {
        return Err(PathPolicyError::ParentTraversal {
            path: path.to_path_buf(),
        });
    }
    Ok(())
}

fn normalize_with_existing_ancestor(path: &Path) -> Result<PathBuf, PathPolicyError> {
    let mut existing_ancestor = path;
    let mut missing_components: Vec<OsString> = Vec::new();

    loop {
        match std::fs::symlink_metadata(existing_ancestor) {
            Ok(_) => {
                if existing_ancestor != path {
                    let metadata = std::fs::metadata(existing_ancestor).map_err(|source| {
                        PathPolicyError::CannotResolve {
                            path: existing_ancestor.to_path_buf(),
                            source,
                        }
                    })?;
                    if !metadata.is_dir() {
                        return Err(PathPolicyError::NotDirectory {
                            path: existing_ancestor.to_path_buf(),
                        });
                    }
                }
                break;
            }
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                let component = existing_ancestor.file_name().ok_or_else(|| {
                    PathPolicyError::CannotResolve {
                        path: path.to_path_buf(),
                        source: error,
                    }
                })?;
                missing_components.push(component.to_os_string());
                existing_ancestor =
                    existing_ancestor
                        .parent()
                        .ok_or_else(|| PathPolicyError::CannotResolve {
                            path: path.to_path_buf(),
                            source: std::io::Error::from(std::io::ErrorKind::NotFound),
                        })?;
            }
            Err(source) => {
                return Err(PathPolicyError::CannotResolve {
                    path: existing_ancestor.to_path_buf(),
                    source,
                });
            }
        }
    }

    let mut normalized =
        existing_ancestor
            .canonicalize()
            .map_err(|source| PathPolicyError::CannotResolve {
                path: existing_ancestor.to_path_buf(),
                source,
            })?;
    for component in missing_components.iter().rev() {
        normalized.push(component);
    }
    Ok(normalized)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn data_dir_accepts_absolute_path_outside_home() {
        let external = tempfile::tempdir().unwrap();
        let resolved =
            resolve_data_dir(Some(Path::new("/home/example")), external.path().to_str()).unwrap();
        assert_eq!(resolved, external.path().canonicalize().unwrap());
    }

    #[test]
    fn data_dir_override_does_not_require_home() {
        let external = tempfile::tempdir().unwrap();
        let resolved = resolve_data_dir(None, external.path().to_str()).unwrap();
        assert_eq!(resolved, external.path().canonicalize().unwrap());
    }

    #[test]
    fn data_dir_default_requires_home() {
        let error = resolve_data_dir(None, None).unwrap_err();
        assert!(matches!(error, PathPolicyError::MissingDefaultHome));
    }

    #[test]
    fn data_dir_rejects_relative_and_parent_paths() {
        assert!(matches!(
            validate_data_dir(Path::new("relative/data")),
            Err(PathPolicyError::NotAbsolute { .. })
        ));
        assert!(matches!(
            validate_data_dir(&std::env::temp_dir().join("../var/tokenless")),
            Err(PathPolicyError::ParentTraversal { .. })
        ));
    }

    #[test]
    fn data_dir_rejects_root_and_existing_file() {
        assert!(matches!(
            validate_data_dir(std::env::temp_dir().ancestors().last().unwrap()),
            Err(PathPolicyError::RootDataDirectory { .. })
        ));
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join("file");
        std::fs::write(&file, "not a directory").unwrap();
        assert!(matches!(
            validate_data_dir(&file),
            Err(PathPolicyError::NotDirectory { .. })
        ));
    }

    #[test]
    fn database_path_accepts_home_or_selected_data_dir() {
        let home = tempfile::tempdir().unwrap();
        let external = tempfile::tempdir().unwrap();
        let home_db = home.path().join("stats.db");
        let external_db = external.path().join("stats.db");
        let roots = [home.path(), external.path()];

        assert!(validate_database_path(&home_db, &roots).is_ok());
        assert!(validate_database_path(&external_db, &roots).is_ok());
    }

    #[test]
    fn database_path_rejects_outside_roots() {
        let home = tempfile::tempdir().unwrap();
        let external = tempfile::tempdir().unwrap();
        let outside = tempfile::tempdir().unwrap();
        let roots = [home.path(), external.path()];
        let error = validate_database_path(&outside.path().join("stats.db"), &roots).unwrap_err();
        assert!(matches!(error, PathPolicyError::OutsideTrustedRoots { .. }));
    }

    #[cfg(unix)]
    #[test]
    fn state_dir_is_private_and_preserves_existing_permissions() {
        use std::os::unix::fs::PermissionsExt;

        let root = tempfile::tempdir().unwrap();
        let created = root.path().join("created/nested");
        ensure_state_dir(&created).unwrap();
        assert_eq!(
            created
                .parent()
                .unwrap()
                .metadata()
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o700
        );
        assert_eq!(
            created.metadata().unwrap().permissions().mode() & 0o777,
            0o700
        );

        std::fs::set_permissions(&created, std::fs::Permissions::from_mode(0o750)).unwrap();
        ensure_state_dir(&created).unwrap();
        assert_eq!(
            created.metadata().unwrap().permissions().mode() & 0o777,
            0o750
        );
    }

    #[cfg(unix)]
    #[test]
    fn database_path_rejects_symlink_file() {
        use std::os::unix::fs::symlink;

        let dir = tempfile::tempdir().unwrap();
        let target = dir.path().join("target.db");
        let link = dir.path().join("stats.db");
        std::fs::write(&target, "db").unwrap();
        symlink(&target, &link).unwrap();

        let error = validate_database_path(&link, &[dir.path()]).unwrap_err();
        assert!(matches!(error, PathPolicyError::DatabaseSymlink { .. }));
    }

    #[cfg(unix)]
    #[test]
    fn data_dir_canonicalizes_symlink_prefix() {
        use std::os::unix::fs::symlink;

        let root = tempfile::tempdir().unwrap();
        let target = tempfile::tempdir().unwrap();
        let link = root.path().join("data");
        symlink(target.path(), &link).unwrap();

        let resolved = validate_data_dir(&link).unwrap();
        assert_eq!(resolved, target.path().canonicalize().unwrap());
    }

    #[cfg(unix)]
    #[test]
    fn private_database_file_creates_owner_only_and_hardens_existing_and_sidecars() {
        use std::os::unix::fs::PermissionsExt;

        let root = tempfile::tempdir().unwrap();
        let data_dir = root.path().join("shared-dir");
        std::fs::create_dir(&data_dir).unwrap();
        std::fs::set_permissions(&data_dir, std::fs::Permissions::from_mode(0o755)).unwrap();

        // Newly created database file is 0600 even inside a 0755 directory.
        let db_path = data_dir.join("stats.db");
        ensure_private_database_file(&db_path).unwrap();
        assert_eq!(
            db_path.metadata().unwrap().permissions().mode() & 0o7777,
            0o600
        );
        assert_eq!(
            data_dir.metadata().unwrap().permissions().mode() & 0o777,
            0o755
        );

        // Pre-existing permissive database file and sidecars are tightened to 0600.
        std::fs::set_permissions(&db_path, std::fs::Permissions::from_mode(0o644)).unwrap();
        let mut sidecars = Vec::new();
        for suffix in ["-wal", "-shm", "-journal"] {
            let mut sidecar = OsString::from(db_path.as_os_str());
            sidecar.push(suffix);
            let sidecar_path = PathBuf::from(sidecar);
            std::fs::write(&sidecar_path, b"sidecar").unwrap();
            std::fs::set_permissions(&sidecar_path, std::fs::Permissions::from_mode(0o644))
                .unwrap();
            sidecars.push(sidecar_path);
        }
        ensure_private_database_file(&db_path).unwrap();
        assert_eq!(
            db_path.metadata().unwrap().permissions().mode() & 0o7777,
            0o600
        );
        for sidecar_path in &sidecars {
            assert_eq!(
                sidecar_path.metadata().unwrap().permissions().mode() & 0o7777,
                0o600
            );
        }

        // Symlink database path is rejected without altering its target's mode.
        let target = root.path().join("target.db");
        std::fs::write(&target, b"target").unwrap();
        std::fs::set_permissions(&target, std::fs::Permissions::from_mode(0o644)).unwrap();
        let link = data_dir.join("link.db");
        std::os::unix::fs::symlink(&target, &link).unwrap();
        let error = ensure_private_database_file(&link).unwrap_err();
        assert_eq!(error.kind(), std::io::ErrorKind::InvalidInput);
        assert_eq!(
            target.metadata().unwrap().permissions().mode() & 0o777,
            0o644
        );

        // Symlink sidecar is rejected without altering its target's mode or
        // creating the main database file.
        let sidecar_target = root.path().join("external-wal");
        std::fs::write(&sidecar_target, b"external").unwrap();
        std::fs::set_permissions(&sidecar_target, std::fs::Permissions::from_mode(0o644)).unwrap();
        let other_db = data_dir.join("other.db");
        let mut link_wal = OsString::from(other_db.as_os_str());
        link_wal.push("-wal");
        std::os::unix::fs::symlink(&sidecar_target, Path::new(&link_wal)).unwrap();
        let sidecar_link_error = ensure_private_database_file(&other_db).unwrap_err();
        assert_eq!(sidecar_link_error.kind(), std::io::ErrorKind::InvalidInput);
        assert!(!other_db.exists());
        assert_eq!(
            sidecar_target.metadata().unwrap().permissions().mode() & 0o777,
            0o644
        );

        // Non-regular sidecar directory is rejected without creating the main DB.
        let dir_sidecar_db = data_dir.join("dir-sidecar.db");
        let mut dir_journal = OsString::from(dir_sidecar_db.as_os_str());
        dir_journal.push("-journal");
        std::fs::create_dir(Path::new(&dir_journal)).unwrap();
        let sidecar_dir_error = ensure_private_database_file(&dir_sidecar_db).unwrap_err();
        assert_eq!(sidecar_dir_error.kind(), std::io::ErrorKind::InvalidInput);
        assert!(!dir_sidecar_db.exists());

        // Non-regular directory path is rejected.
        let dir_as_db = data_dir.join("dir.db");
        std::fs::create_dir(&dir_as_db).unwrap();
        let dir_error = ensure_private_database_file(&dir_as_db).unwrap_err();
        assert_eq!(dir_error.kind(), std::io::ErrorKind::InvalidInput);
    }

    #[cfg(unix)]
    #[test]
    fn sidecar_chmod_failure_fails_closed_when_group_or_other_bits_exist() {
        use std::os::unix::fs::PermissionsExt;

        let root = tempfile::tempdir().unwrap();
        let db_path = root.path().join("stats.db");
        std::fs::write(&db_path, b"db").unwrap();
        std::fs::set_permissions(&db_path, std::fs::Permissions::from_mode(0o600)).unwrap();

        // Absent sidecars are benign and never invoke chmod.
        let mut calls = 0usize;
        restrict_database_sidecars_with(&db_path, |_| {
            calls += 1;
            Err(std::io::Error::new(
                std::io::ErrorKind::PermissionDenied,
                "injected EPERM",
            ))
        })
        .unwrap();
        assert_eq!(calls, 0);

        // An existing world-readable sidecar whose chmod fails MUST propagate
        // PermissionDenied so callers refuse to write sensitive stats.
        let mut wal = OsString::from(db_path.as_os_str());
        wal.push("-wal");
        let wal_path = PathBuf::from(wal);
        std::fs::write(&wal_path, b"wal").unwrap();
        std::fs::set_permissions(&wal_path, std::fs::Permissions::from_mode(0o644)).unwrap();
        let error = restrict_database_sidecars_with(&db_path, |_| {
            Err(std::io::Error::new(
                std::io::ErrorKind::PermissionDenied,
                "injected EPERM",
            ))
        })
        .unwrap_err();
        assert_eq!(error.kind(), std::io::ErrorKind::PermissionDenied);
        assert!(
            error
                .to_string()
                .contains("cannot restrict database sidecar"),
            "unexpected error: {error}"
        );

        // When no group/other bits are set (0400), EPERM/ENOTSUP is tolerated.
        std::fs::set_permissions(&wal_path, std::fs::Permissions::from_mode(0o400)).unwrap();
        restrict_database_sidecars_with(&db_path, |_| {
            Err(std::io::Error::new(
                std::io::ErrorKind::PermissionDenied,
                "injected EPERM",
            ))
        })
        .unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn chmod_error_tolerance_fails_closed_when_group_or_other_bits_exist() {
        assert!(!should_tolerate_chmod_error(
            0o644,
            std::io::ErrorKind::PermissionDenied
        ));
        assert!(!should_tolerate_chmod_error(
            0o640,
            std::io::ErrorKind::PermissionDenied
        ));
        assert!(!should_tolerate_chmod_error(
            0o604,
            std::io::ErrorKind::Unsupported
        ));
        assert!(should_tolerate_chmod_error(
            0o400,
            std::io::ErrorKind::PermissionDenied
        ));
        assert!(should_tolerate_chmod_error(
            0o2600,
            std::io::ErrorKind::Unsupported
        ));
        assert!(!should_tolerate_chmod_error(
            0o400,
            std::io::ErrorKind::NotFound
        ));
    }
}
