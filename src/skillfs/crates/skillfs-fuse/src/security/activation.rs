//! A1: Activation File Consumer.
//!
//! Consumes `<skill_dir>/.skill-meta/activation.json` and translates the
//! payload into [`ActiveTarget::Snapshot`] or [`ActiveTarget::Hidden`].
//!
//! The activation file is the runtime contract between SkillFS and an
//! external security daemon: the daemon writes the file; SkillFS reads
//! it at startup (and, in later packages, on explicit refresh).
//!
//! Validation rules (intentionally strict):
//!
//! * `schemaVersion` must be exactly `1`.
//! * `target = null` maps to [`ActiveTarget::Hidden`].
//! * Non-null `target` must be a relative path under
//!   `.skill-meta/versions/<version>.snapshot`.
//! * Absolute paths, empty strings, `..` traversal, non-`.snapshot`
//!   suffixes, foreign roots, and malformed JSON are rejected.
//! * The resolved snapshot directory must exist and must stay within the
//!   owning `skill_dir`.
//! * Any validation failure maps to hidden with a diagnostic error.

use std::ffi::CString;
use std::path::{Component, Path, PathBuf};

use skillfs_core::backing::BackingPath;

use super::active::ActiveTarget;

/// The only `schemaVersion` accepted by A1.
pub const ACTIVATION_SCHEMA_VERSION: u64 = 1;

/// Relative path from `skill_dir` to the activation file.
pub const ACTIVATION_FILE: &str = ".skill-meta/activation.json";

/// Extended attribute name for the activation record on `skill_dir`.
///
/// A2: the external daemon writes this xattr on the skill directory with
/// the same JSON payload as `activation.json`. SkillFS prefers this
/// source when present; falls back to the file when the xattr is absent
/// or unsupported by the filesystem.
pub const ACTIVATION_XATTR: &str = "user.agent_sec.skill_ledger.activation";

/// Required prefix for a non-null activation target.
const SNAPSHOT_PREFIX: &str = ".skill-meta/versions/";

/// Required suffix for the snapshot directory component.
const SNAPSHOT_SUFFIX: &str = ".snapshot";

// ─────────────────────────────────────────────────────────────────────────────
// Error
// ─────────────────────────────────────────────────────────────────────────────

#[derive(Debug)]
pub enum ActivationError {
    Io(std::io::Error),
    InvalidJson {
        reason: String,
    },
    UnsupportedSchema {
        got: String,
    },
    InvalidTarget {
        reason: String,
    },
    SnapshotNotFound {
        path: PathBuf,
    },
    SnapshotNotDirectory {
        path: PathBuf,
    },
    SnapshotEscapesSkillDir {
        path: PathBuf,
    },
    /// A2: the xattr exists but contains invalid content (malformed JSON,
    /// unsupported schema, bad target). Fail-safe hidden; no fallback to
    /// `activation.json`.
    XattrInvalid {
        reason: String,
    },
    /// A2: both the xattr and `activation.json` exist and parse
    /// successfully, but their `target` fields disagree. Fail-safe hidden.
    XattrJsonMismatch {
        xattr_target: Option<PathBuf>,
        json_target: Option<PathBuf>,
    },
    /// A2: `lgetxattr` returned an unexpected error (not ENODATA /
    /// ENOTSUP / EOPNOTSUPP). The xattr subsystem is nominally present
    /// but broken — fail-safe hidden, do not fall back to
    /// `activation.json` (which may be stale).
    XattrReadError {
        errno: i32,
    },
    /// `skill_dir`, `.skill-meta`, or `activation.json` is a symbolic link or
    /// non-regular file (e.g. FIFO, directory, socket). Rejected deterministically
    /// so poll-based reload transitions to `FailSafeHidden` instead of retrying
    /// like a transient `ENOENT` I/O race.
    UnsafeActivationFile {
        path: PathBuf,
        reason: String,
    },
}

impl std::fmt::Display for ActivationError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            ActivationError::Io(e) => write!(f, "activation I/O error: {e}"),
            ActivationError::InvalidJson { reason } => {
                write!(f, "activation JSON invalid: {reason}")
            }
            ActivationError::UnsupportedSchema { got } => {
                write!(
                    f,
                    "activation schemaVersion '{got}' not supported (expected {ACTIVATION_SCHEMA_VERSION})"
                )
            }
            ActivationError::InvalidTarget { reason } => {
                write!(f, "activation target invalid: {reason}")
            }
            ActivationError::SnapshotNotFound { path } => {
                write!(
                    f,
                    "activation snapshot does not exist: '{}'",
                    path.display()
                )
            }
            ActivationError::SnapshotNotDirectory { path } => {
                write!(
                    f,
                    "activation snapshot is not a directory: '{}'",
                    path.display()
                )
            }
            ActivationError::SnapshotEscapesSkillDir { path } => {
                write!(
                    f,
                    "activation snapshot escapes skill dir: '{}'",
                    path.display()
                )
            }
            ActivationError::XattrInvalid { reason } => {
                write!(f, "activation xattr invalid: {reason}")
            }
            ActivationError::XattrJsonMismatch {
                xattr_target,
                json_target,
            } => {
                write!(
                    f,
                    "activation xattr/json mismatch: xattr target={}, json target={}",
                    xattr_target
                        .as_ref()
                        .map(|p| p.display().to_string())
                        .unwrap_or_else(|| "null".to_string()),
                    json_target
                        .as_ref()
                        .map(|p| p.display().to_string())
                        .unwrap_or_else(|| "null".to_string()),
                )
            }
            ActivationError::XattrReadError { errno } => {
                write!(
                    f,
                    "activation xattr read failed with unexpected errno {errno}"
                )
            }
            ActivationError::UnsafeActivationFile { path, reason } => {
                write!(
                    f,
                    "activation file rejected ({reason}): '{}'",
                    path.display()
                )
            }
        }
    }
}

impl std::error::Error for ActivationError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            ActivationError::Io(e) => Some(e),
            _ => None,
        }
    }
}

// ─────────────────────────────────────────────────────────────────────────────
// ActivationRecord
// ─────────────────────────────────────────────────────────────────────────────

/// Parsed, validated activation record.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ActivationRecord {
    pub schema_version: u64,
    /// `None` means hidden; `Some(path)` is a validated relative snapshot
    /// path under `.skill-meta/versions/<version>.snapshot`.
    pub target: Option<PathBuf>,
}

impl ActivationRecord {
    /// Parse and validate an activation record from JSON bytes.
    pub fn from_json_str(s: &str) -> Result<Self, ActivationError> {
        // Parse into a generic Value first so we can distinguish
        // `"target": null` (present, null) from a missing key.
        let obj: serde_json::Value =
            serde_json::from_str(s).map_err(|e| ActivationError::InvalidJson {
                reason: e.to_string(),
            })?;

        let map = obj
            .as_object()
            .ok_or_else(|| ActivationError::InvalidJson {
                reason: "expected a JSON object".to_string(),
            })?;

        let schema_version = match map.get("schemaVersion") {
            Some(serde_json::Value::Number(n)) => n
                .as_u64()
                .ok_or_else(|| ActivationError::UnsupportedSchema { got: n.to_string() })?,
            Some(other) => {
                return Err(ActivationError::UnsupportedSchema {
                    got: other.to_string(),
                });
            }
            None => {
                return Err(ActivationError::InvalidJson {
                    reason: "missing required field 'schemaVersion'".to_string(),
                });
            }
        };

        if schema_version != ACTIVATION_SCHEMA_VERSION {
            return Err(ActivationError::UnsupportedSchema {
                got: schema_version.to_string(),
            });
        }

        // Distinguish: key present with null value vs. key absent.
        let target = match map.get("target") {
            Some(serde_json::Value::Null) => None,
            Some(serde_json::Value::String(s)) => {
                let path = validate_activation_target(s)?;
                Some(path)
            }
            Some(other) => {
                return Err(ActivationError::InvalidTarget {
                    reason: format!("target must be a string or null, got {}", other),
                });
            }
            None => {
                return Err(ActivationError::InvalidJson {
                    reason: "missing required field 'target'".to_string(),
                });
            }
        };

        Ok(Self {
            schema_version,
            target,
        })
    }
}

// ─────────────────────────────────────────────────────────────────────────────
// Target path validation
// ─────────────────────────────────────────────────────────────────────────────

/// Validate the `target` string from `activation.json`.
///
/// Rules (all lexical, no I/O):
///
/// * Non-empty.
/// * Not absolute.
/// * No `.` / `..` / NUL components.
/// * Must start with `.skill-meta/versions/`.
/// * Must have exactly one component after the prefix (the snapshot dir).
/// * That component must end with `.snapshot`.
fn validate_activation_target(raw: &str) -> Result<PathBuf, ActivationError> {
    if raw.is_empty() {
        return Err(ActivationError::InvalidTarget {
            reason: "target must be non-empty".to_string(),
        });
    }
    if raw.contains('\0') {
        return Err(ActivationError::InvalidTarget {
            reason: "target must not contain NUL bytes".to_string(),
        });
    }

    let path = Path::new(raw);

    if path.is_absolute() {
        return Err(ActivationError::InvalidTarget {
            reason: format!("must be relative, got absolute '{raw}'"),
        });
    }

    // Path::components() would discard internal dots and repeated separators.
    let snapshot_name = raw
        .strip_prefix(SNAPSHOT_PREFIX)
        .filter(|name| !name.contains('/'))
        .ok_or_else(|| ActivationError::InvalidTarget {
            reason: format!("expected '{SNAPSHOT_PREFIX}<version>.snapshot', got '{raw}'"),
        })?;

    if !snapshot_name.ends_with(SNAPSHOT_SUFFIX) {
        return Err(ActivationError::InvalidTarget {
            reason: format!(
                "snapshot component must end with '{SNAPSHOT_SUFFIX}', got '{snapshot_name}'"
            ),
        });
    }

    Ok(path.to_path_buf())
}

// ─────────────────────────────────────────────────────────────────────────────
// Conversion to ActiveTarget
// ─────────────────────────────────────────────────────────────────────────────

/// Open a single path component relative to an open directory fd without
/// following symlinks, requiring a directory.
pub(super) fn open_dir_nofollow_at(
    parent: &std::fs::File,
    component: &str,
) -> std::io::Result<std::fs::File> {
    use std::os::fd::{AsRawFd, FromRawFd};

    let c_name =
        CString::new(component).map_err(|_| std::io::Error::from_raw_os_error(libc::EINVAL))?;
    let fd = unsafe {
        libc::openat(
            parent.as_raw_fd(),
            c_name.as_ptr(),
            libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
        )
    };
    if fd < 0 {
        let err = std::io::Error::last_os_error();
        if err.raw_os_error() == Some(libc::ENOTDIR) && is_symlink_at(parent, component) {
            return Err(std::io::Error::from_raw_os_error(libc::ELOOP));
        }
        return Err(err);
    }
    // SAFETY: `fd` was just returned by `openat(2)` and is uniquely owned here.
    Ok(unsafe { std::fs::File::from_raw_fd(fd) })
}

/// Check whether `component` under `parent` is a symbolic link (`lstat` via `fstatat`).
fn is_symlink_at(parent: &std::fs::File, component: &str) -> bool {
    use std::os::fd::AsRawFd;

    let Ok(c_name) = CString::new(component) else {
        return false;
    };
    let mut st: libc::stat = unsafe { std::mem::zeroed() };
    let rc = unsafe {
        libc::fstatat(
            parent.as_raw_fd(),
            c_name.as_ptr(),
            &mut st,
            libc::AT_SYMLINK_NOFOLLOW,
        )
    };
    rc == 0 && (st.st_mode & libc::S_IFMT) == libc::S_IFLNK
}

/// Open `skill_dir` itself without following a final symlink component.
///
/// Strips trailing `/` bytes (preserving `"/"`) so POSIX trailing-slash
/// symlink resolution cannot bypass `O_NOFOLLOW`.
pub(super) fn open_skill_dir_nofollow(skill_dir: &Path) -> std::io::Result<std::fs::File> {
    use std::ffi::OsStr;
    use std::os::fd::FromRawFd;
    use std::os::unix::ffi::OsStrExt;

    let mut raw = skill_dir.as_os_str().as_bytes();
    while raw.len() > 1 && raw.ends_with(b"/") {
        raw = &raw[..raw.len() - 1];
    }
    let normalized = Path::new(OsStr::from_bytes(raw));
    let c_path = CString::new(raw).map_err(|_| std::io::Error::from_raw_os_error(libc::EINVAL))?;
    let fd = unsafe {
        libc::open(
            c_path.as_ptr(),
            libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
        )
    };
    if fd < 0 {
        let err = std::io::Error::last_os_error();
        if err.raw_os_error() == Some(libc::ENOTDIR)
            && std::fs::symlink_metadata(normalized).is_ok_and(|m| m.file_type().is_symlink())
        {
            return Err(std::io::Error::from_raw_os_error(libc::ELOOP));
        }
        return Err(err);
    }
    // SAFETY: `fd` was just returned by `open(2)` and is uniquely owned here.
    Ok(unsafe { std::fs::File::from_raw_fd(fd) })
}

/// Open `skill_dir` under `source_root` without following symlinks at any
/// component below `source_root`.
pub(super) fn open_skill_dir_under_root(
    source_root: &Path,
    skill_dir: &Path,
) -> std::io::Result<std::fs::File> {
    BackingPath::new(source_root, skill_dir).open(libc::O_RDONLY | libc::O_DIRECTORY, 0)
}

fn map_skill_dir_open_error(
    skill_dir: &Path,
    err: std::io::Error,
    under_root: bool,
) -> ActivationError {
    match err.raw_os_error() {
        Some(libc::ELOOP) => ActivationError::UnsafeActivationFile {
            path: skill_dir.to_path_buf(),
            reason: if under_root {
                "skill path contains a symbolic link under source root".to_string()
            } else {
                "skill directory is a symbolic link".to_string()
            },
        },
        Some(libc::ENOTDIR) => ActivationError::UnsafeActivationFile {
            path: skill_dir.to_path_buf(),
            reason: if under_root {
                "skill path contains a symbolic link or non-directory component under source root"
                    .to_string()
            } else {
                "skill directory is not a directory".to_string()
            },
        },
        Some(libc::EXDEV) | Some(libc::EINVAL) if under_root => {
            ActivationError::SnapshotEscapesSkillDir {
                path: skill_dir.to_path_buf(),
            }
        }
        _ => ActivationError::Io(err),
    }
}

/// Read `<skill_dir>/.skill-meta/activation.json` relative to an already-pinned
/// `skill_fd` without following symlinks on `.skill-meta` or `activation.json`,
/// and rejecting non-regular files.
fn read_activation_file_from_dir_fd(
    skill_fd: &std::fs::File,
    skill_dir: &Path,
) -> Result<String, ActivationError> {
    use std::io::Read;
    use std::os::fd::{AsRawFd, FromRawFd};

    let mut owned_fd: Option<std::fs::File> = None;
    let mut components = Path::new(ACTIVATION_FILE).components().peekable();
    let mut cur_path = skill_dir.to_path_buf();
    let file_name = loop {
        let Some(Component::Normal(seg)) = components.next() else {
            return Err(ActivationError::Io(std::io::Error::from_raw_os_error(
                libc::EINVAL,
            )));
        };
        let seg_str = seg
            .to_str()
            .ok_or_else(|| ActivationError::Io(std::io::Error::from_raw_os_error(libc::EINVAL)))?;
        cur_path.push(seg);
        if components.peek().is_none() {
            break seg_str;
        }
        let parent_fd = owned_fd.as_ref().unwrap_or(skill_fd);
        let next_fd =
            open_dir_nofollow_at(parent_fd, seg_str).map_err(|e| match e.raw_os_error() {
                Some(libc::ELOOP) => ActivationError::UnsafeActivationFile {
                    path: cur_path.clone(),
                    reason: format!("'{seg_str}' is a symbolic link"),
                },
                Some(libc::ENOTDIR) => ActivationError::UnsafeActivationFile {
                    path: cur_path.clone(),
                    reason: format!("'{seg_str}' is not a directory"),
                },
                _ => ActivationError::Io(e),
            })?;
        owned_fd = Some(next_fd);
    };

    let parent_fd = owned_fd.as_ref().unwrap_or(skill_fd);
    let c_file = CString::new(file_name)
        .map_err(|_| ActivationError::Io(std::io::Error::from_raw_os_error(libc::EINVAL)))?;
    let fd = unsafe {
        libc::openat(
            parent_fd.as_raw_fd(),
            c_file.as_ptr(),
            libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC,
        )
    };
    if fd < 0 {
        let err = std::io::Error::last_os_error();
        return Err(match err.raw_os_error() {
            Some(libc::ELOOP) => ActivationError::UnsafeActivationFile {
                path: cur_path,
                reason: format!("'{file_name}' is a symbolic link"),
            },
            Some(libc::ENXIO) | Some(libc::EOPNOTSUPP) => ActivationError::UnsafeActivationFile {
                path: cur_path,
                reason: format!("'{file_name}' is not a regular file"),
            },
            Some(libc::ENOENT) => ActivationError::Io(err),
            _ => {
                // An unreadable (e.g. mode 0o000) FIFO or directory fails
                // `openat` with `EACCES` before `file.metadata()` runs; check
                // `fstatat(AT_SYMLINK_NOFOLLOW)` so non-regular tampering still
                // maps deterministically to `UnsafeActivationFile`.
                let mut st: libc::stat = unsafe { std::mem::zeroed() };
                let rc = unsafe {
                    libc::fstatat(
                        parent_fd.as_raw_fd(),
                        c_file.as_ptr(),
                        &mut st,
                        libc::AT_SYMLINK_NOFOLLOW,
                    )
                };
                if rc == 0 && (st.st_mode & libc::S_IFMT) != libc::S_IFREG {
                    ActivationError::UnsafeActivationFile {
                        path: cur_path,
                        reason: format!("'{file_name}' is not a regular file"),
                    }
                } else {
                    ActivationError::Io(err)
                }
            }
        });
    }
    // SAFETY: `fd` was just returned by `openat(2)` and is uniquely owned here.
    let mut file = unsafe { std::fs::File::from_raw_fd(fd) };
    let meta = file.metadata().map_err(ActivationError::Io)?;
    if !meta.file_type().is_file() {
        return Err(ActivationError::UnsafeActivationFile {
            path: cur_path,
            reason: format!("'{file_name}' is not a regular file"),
        });
    }
    let mut content = String::new();
    file.read_to_string(&mut content)
        .map_err(ActivationError::Io)?;
    Ok(content)
}

/// Read and parse `<skill_dir>/.skill-meta/activation.json`, validate
/// the target path against the real filesystem, and return the
/// corresponding [`ActiveTarget`].
///
/// On any error the caller should map the result to
/// [`ActiveTarget::Hidden`] — this function does **not** do that
/// automatically so the caller can log the diagnostic reason.
pub fn load_activation(skill_dir: &Path) -> Result<ActiveTarget, ActivationError> {
    let skill_fd = open_skill_dir_nofollow(skill_dir)
        .map_err(|e| map_skill_dir_open_error(skill_dir, e, false))?;
    load_activation_from_dir_fd(None, &skill_fd, skill_dir)
}

fn load_activation_from_dir_fd(
    source_root: Option<&Path>,
    skill_fd: &std::fs::File,
    skill_dir: &Path,
) -> Result<ActiveTarget, ActivationError> {
    let content = read_activation_file_from_dir_fd(skill_fd, skill_dir)?;
    let record = ActivationRecord::from_json_str(&content)?;
    resolve_activation_from_dir_fd(source_root, skill_fd, skill_dir, &record)
}

/// Convert a parsed [`ActivationRecord`] into an [`ActiveTarget`],
/// validating the snapshot path against the filesystem without following
/// symlinks at any component beneath `skill_dir`.
pub fn resolve_activation(
    skill_dir: &Path,
    record: &ActivationRecord,
) -> Result<ActiveTarget, ActivationError> {
    match &record.target {
        None => Ok(ActiveTarget::Hidden {
            reason: "activation target is null".to_string(),
        }),
        Some(rel_target) => {
            let raw_target = rel_target
                .to_str()
                .ok_or_else(|| ActivationError::InvalidTarget {
                    reason: "target must be valid UTF-8".to_string(),
                })?;
            let validated_rel = validate_activation_target(raw_target)?;
            let snapshot_dir = skill_dir.join(&validated_rel);

            // Reject a symlinked `skill_dir` before traversing its children.
            let skill_fd = match open_skill_dir_nofollow(skill_dir) {
                Ok(fd) => fd,
                Err(e) => {
                    return match e.raw_os_error() {
                        Some(libc::ENOENT) => {
                            Err(ActivationError::SnapshotNotFound { path: snapshot_dir })
                        }
                        Some(libc::ELOOP) => Err(ActivationError::SnapshotEscapesSkillDir {
                            path: skill_dir.to_path_buf(),
                        }),
                        Some(libc::ENOTDIR) => Err(ActivationError::SnapshotNotDirectory {
                            path: skill_dir.to_path_buf(),
                        }),
                        _ => Err(ActivationError::Io(e)),
                    };
                }
            };

            resolve_activation_from_dir_fd(None, &skill_fd, skill_dir, record)
        }
    }
}

fn resolve_activation_from_dir_fd(
    source_root: Option<&Path>,
    skill_fd: &std::fs::File,
    skill_dir: &Path,
    record: &ActivationRecord,
) -> Result<ActiveTarget, ActivationError> {
    match &record.target {
        None => Ok(ActiveTarget::Hidden {
            reason: "activation target is null".to_string(),
        }),
        Some(rel_target) => {
            let raw_target = rel_target
                .to_str()
                .ok_or_else(|| ActivationError::InvalidTarget {
                    reason: "target must be valid UTF-8".to_string(),
                })?;
            let validated_rel = validate_activation_target(raw_target)?;
            let snapshot_dir = skill_dir.join(&validated_rel);

            // Step through `.skill-meta` -> `versions` -> `<version>.snapshot`
            // with O_DIRECTORY | O_NOFOLLOW relative to the pinned skill fd so
            // an intra-skill symlink (such as `v000001.snapshot -> ../..` back
            // to live source or `..` to `.skill-meta`) cannot pass containment.
            let mut owned_fd: Option<std::fs::File> = None;
            let mut cur_path = skill_dir.to_path_buf();
            for comp in validated_rel.components() {
                let Component::Normal(name_os) = comp else {
                    return Err(ActivationError::InvalidTarget {
                        reason: format!("unexpected path component in '{raw_target}'"),
                    });
                };
                let name = name_os
                    .to_str()
                    .ok_or_else(|| ActivationError::InvalidTarget {
                        reason: "target must be valid UTF-8".to_string(),
                    })?;
                cur_path.push(name);
                let parent_fd = owned_fd.as_ref().unwrap_or(skill_fd);
                match open_dir_nofollow_at(parent_fd, name) {
                    Ok(next_fd) => owned_fd = Some(next_fd),
                    Err(e) => {
                        return match e.raw_os_error() {
                            Some(libc::ENOENT) => {
                                Err(ActivationError::SnapshotNotFound { path: snapshot_dir })
                            }
                            Some(libc::ELOOP) => {
                                Err(ActivationError::SnapshotEscapesSkillDir { path: cur_path })
                            }
                            Some(libc::ENOTDIR) => {
                                Err(ActivationError::SnapshotNotDirectory { path: cur_path })
                            }
                            _ => Err(ActivationError::Io(e)),
                        };
                    }
                }
            }

            // Defense in depth: require exact canonical placement under
            // `<skill_canon>/.skill-meta/versions/<version>.snapshot` (and,
            // when root-scoped, under `<root_canon>/<rel_skill>`).
            let skill_canon = skill_dir.canonicalize().map_err(ActivationError::Io)?;
            if let Some(root) = source_root {
                let rel_skill = skill_dir.strip_prefix(root).map_err(|_| {
                    ActivationError::SnapshotEscapesSkillDir {
                        path: skill_dir.to_path_buf(),
                    }
                })?;
                let root_canon = root.canonicalize().map_err(ActivationError::Io)?;
                if skill_canon != root_canon.join(rel_skill) {
                    return Err(ActivationError::SnapshotEscapesSkillDir { path: skill_canon });
                }
            }
            let snapshot_canon = snapshot_dir.canonicalize().map_err(ActivationError::Io)?;
            let expected_canon = skill_canon.join(&validated_rel);

            if snapshot_canon != expected_canon {
                return Err(ActivationError::SnapshotEscapesSkillDir {
                    path: snapshot_canon,
                });
            }

            let version = validated_rel
                .file_name()
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or_else(|| validated_rel.to_string_lossy().into_owned());

            Ok(ActiveTarget::Snapshot {
                snapshot_dir,
                version,
            })
        }
    }
}

// ─────────────────────────────────────────────────────────────────────────────
// A2: Prefer-xattr activation loading
// ─────────────────────────────────────────────────────────────────────────────

/// A2 entry point: load activation state for a single skill, preferring
/// the xattr source with `activation.json` as a fallback.
///
/// Pins `skill_dir` once via `O_NOFOLLOW | O_DIRECTORY` so the xattr read,
/// `activation.json` consistency check, and snapshot walk operate on the
/// same directory inode.
pub fn load_activation_prefer_xattr(skill_dir: &Path) -> Result<ActiveTarget, ActivationError> {
    let skill_fd = open_skill_dir_nofollow(skill_dir)
        .map_err(|e| map_skill_dir_open_error(skill_dir, e, false))?;
    load_activation_prefer_xattr_from_dir_fd(None, &skill_fd, skill_dir)
}

/// Root-anchored A2 entry point: pins every component below `source_root`
/// without following symlinks, then loads activation from the pinned
/// directory fd (xattr primary, `activation.json` fallback).
pub fn load_activation_prefer_xattr_under_root(
    source_root: &Path,
    skill_dir: &Path,
) -> Result<ActiveTarget, ActivationError> {
    let skill_fd = open_skill_dir_under_root(source_root, skill_dir)
        .map_err(|e| map_skill_dir_open_error(skill_dir, e, true))?;
    load_activation_prefer_xattr_from_dir_fd(Some(source_root), &skill_fd, skill_dir)
}

fn load_activation_prefer_xattr_from_dir_fd(
    source_root: Option<&Path>,
    skill_fd: &std::fs::File,
    skill_dir: &Path,
) -> Result<ActiveTarget, ActivationError> {
    match read_activation_xattr_fd(skill_fd) {
        XattrReadOutcome::Present(xattr_str) => {
            let xattr_record = ActivationRecord::from_json_str(&xattr_str).map_err(|e| {
                ActivationError::XattrInvalid {
                    reason: e.to_string(),
                }
            })?;

            // Check whether activation.json also exists and agrees (without
            // following symlinks or blocking on non-regular files).
            match read_activation_file_from_dir_fd(skill_fd, skill_dir) {
                Ok(json_content) => {
                    if let Ok(json_record) = ActivationRecord::from_json_str(&json_content) {
                        if xattr_record.target != json_record.target {
                            return Err(ActivationError::XattrJsonMismatch {
                                xattr_target: xattr_record.target,
                                json_target: json_record.target,
                            });
                        }
                    }
                    // json invalid is fine — xattr is authoritative.
                }
                Err(e @ ActivationError::UnsafeActivationFile { .. }) => {
                    return Err(e);
                }
                Err(_) => {
                    // json missing or unreadable is fine — xattr is authoritative.
                }
            }

            resolve_activation_from_dir_fd(source_root, skill_fd, skill_dir, &xattr_record)
        }
        XattrReadOutcome::Absent => load_activation_from_dir_fd(source_root, skill_fd, skill_dir),
        XattrReadOutcome::OsError(errno) => Err(ActivationError::XattrReadError { errno }),
    }
}

// ─────────────────────────────────────────────────────────────────────────────
// A2: Physical xattr reader (no-follow, bypasses FUSE)
// ─────────────────────────────────────────────────────────────────────────────

/// Outcome of trying to read the activation xattr from `skill_dir`.
#[derive(Debug)]
pub enum XattrReadOutcome {
    /// Xattr present and successfully read as UTF-8.
    Present(String),
    /// Xattr absent (`ENODATA`) or filesystem does not support user
    /// xattrs (`ENOTSUP` / `EOPNOTSUPP`). Caller should fall back to
    /// `activation.json`.
    Absent,
    /// Xattr system call failed with an unexpected errno (e.g. `EACCES`,
    /// `EIO`, `ERANGE`). Caller must fail-safe hidden — do NOT fall back
    /// to `activation.json`.
    OsError(i32),
}

/// Classify an `lgetxattr` errno into `Absent` (safe to fallback) or
/// `OsError` (fail-safe hidden).
///
/// Only `ENODATA` (xattr does not exist) and `ENOTSUP` / `EOPNOTSUPP`
/// (filesystem does not support user xattrs) are treated as "absent".
/// Everything else — `EACCES`, `EIO`, `ERANGE`, etc. — indicates the
/// xattr subsystem is nominally present but broken, so the caller must
/// not silently fall through to a potentially stale `activation.json`.
pub fn classify_xattr_errno(errno: i32) -> XattrReadOutcome {
    if errno == libc::ENODATA || errno == libc::ENOTSUP || errno == libc::EOPNOTSUPP {
        XattrReadOutcome::Absent
    } else {
        XattrReadOutcome::OsError(errno)
    }
}

/// Read the `user.agent_sec.skill_ledger.activation` xattr from an already
/// pinned directory fd using `fgetxattr`.
fn read_activation_xattr_fd(skill_fd: &std::fs::File) -> XattrReadOutcome {
    use std::os::fd::AsRawFd;

    let c_name = match CString::new(ACTIVATION_XATTR) {
        Ok(c) => c,
        Err(_) => return XattrReadOutcome::OsError(libc::EINVAL),
    };

    let needed = unsafe {
        libc::fgetxattr(
            skill_fd.as_raw_fd(),
            c_name.as_ptr(),
            std::ptr::null_mut(),
            0,
        )
    };
    if needed < 0 {
        let e = std::io::Error::last_os_error()
            .raw_os_error()
            .unwrap_or(libc::EIO);
        return classify_xattr_errno(e);
    }
    let needed = needed as usize;
    if needed == 0 {
        return XattrReadOutcome::Present(String::new());
    }
    let mut buf = vec![0u8; needed];
    let got = unsafe {
        libc::fgetxattr(
            skill_fd.as_raw_fd(),
            c_name.as_ptr(),
            buf.as_mut_ptr() as *mut libc::c_void,
            buf.len(),
        )
    };
    if got < 0 {
        let e = std::io::Error::last_os_error()
            .raw_os_error()
            .unwrap_or(libc::EIO);
        return classify_xattr_errno(e);
    }
    buf.truncate(got as usize);
    match String::from_utf8(buf) {
        Ok(s) => XattrReadOutcome::Present(s),
        Err(_) => XattrReadOutcome::Present(String::new()),
    }
}

/// Read the `user.agent_sec.skill_ledger.activation` xattr from the
/// physical `skill_dir` directory using `lgetxattr` (no symlink follow).
///
/// This is intentionally a direct libc call against the *physical* source
/// directory — it does NOT go through the FUSE xattr callback path, so it
/// cannot create a loop and does not affect the T3 `user.*` passthrough
/// semantics.
pub fn read_activation_xattr(skill_dir: &Path) -> XattrReadOutcome {
    use std::os::unix::ffi::OsStrExt;

    let c_path = match CString::new(skill_dir.as_os_str().as_bytes()) {
        Ok(c) => c,
        Err(_) => return XattrReadOutcome::OsError(libc::EINVAL),
    };
    let c_name = match CString::new(ACTIVATION_XATTR) {
        Ok(c) => c,
        Err(_) => return XattrReadOutcome::OsError(libc::EINVAL),
    };

    let needed =
        unsafe { libc::lgetxattr(c_path.as_ptr(), c_name.as_ptr(), std::ptr::null_mut(), 0) };
    if needed < 0 {
        let e = std::io::Error::last_os_error()
            .raw_os_error()
            .unwrap_or(libc::EIO);
        return classify_xattr_errno(e);
    }
    let needed = needed as usize;
    if needed == 0 {
        return XattrReadOutcome::Present(String::new());
    }
    let mut buf = vec![0u8; needed];
    let got = unsafe {
        libc::lgetxattr(
            c_path.as_ptr(),
            c_name.as_ptr(),
            buf.as_mut_ptr() as *mut libc::c_void,
            buf.len(),
        )
    };
    if got < 0 {
        let e = std::io::Error::last_os_error()
            .raw_os_error()
            .unwrap_or(libc::EIO);
        return classify_xattr_errno(e);
    }
    buf.truncate(got as usize);
    match String::from_utf8(buf) {
        Ok(s) => XattrReadOutcome::Present(s),
        Err(_) => XattrReadOutcome::Present(String::new()),
    }
}

/// Fail-safe helper: convert any activation error into a hidden target
/// with a diagnostic reason string.
pub fn fail_safe_hidden(err: &ActivationError) -> ActiveTarget {
    ActiveTarget::Hidden {
        reason: format!("activation fail-safe: {err}"),
    }
}

// ─────────────────────────────────────────────────────────────────────────────
// ActivationMode
// ─────────────────────────────────────────────────────────────────────────────

/// Runtime activation mode. Controls whether SkillFS consumes
/// `activation.json` at startup.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum ActivationMode {
    /// Activation file consumption is disabled. The existing
    /// `--decision-command` path (if any) is the only way to populate the
    /// active-skill resolver. This is the default.
    #[default]
    Off,
    /// Consume `<skill_dir>/.skill-meta/activation.json` at startup.
    File,
}

impl ActivationMode {
    pub fn parse(s: &str) -> Option<Self> {
        match s {
            "off" => Some(Self::Off),
            "file" => Some(Self::File),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Off => "off",
            Self::File => "file",
        }
    }
}

impl std::fmt::Display for ActivationMode {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.as_str())
    }
}

// ─────────────────────────────────────────────────────────────────────────────
// Startup bootstrap
// ─────────────────────────────────────────────────────────────────────────────

/// Enumerate Hermes nested skill leaves under `source_root`.
///
/// Walks the source root physically: first-level dirs are categories
/// (skipping management paths), second-level dirs with `SKILL.md` are
/// skill leaves. Returns skill ids as `"category/skill"`.
pub fn enumerate_hermes_skill_leaves(source_root: &Path) -> Vec<String> {
    use crate::path::is_hermes_management_path;

    let mut leaves = Vec::new();
    let entries = match std::fs::read_dir(source_root) {
        Ok(e) => e,
        Err(_) => return leaves,
    };
    for entry in entries.flatten() {
        // A non-UTF-8 name has no resolvable skill id: the resolver rejects a
        // non-UTF-8 path component (`invalid_canonical_path`), so enumerating
        // one would register an id the mount can never serve. Two distinct
        // names would also collapse onto the same replacement character.
        let Ok(name) = entry.file_name().into_string() else {
            continue;
        };
        if is_hermes_management_path(&name) || name.starts_with('.') {
            continue;
        }
        // No-follow type: a symlinked category is not a managed category
        // (the resolver rejects symlinked components with O_NOFOLLOW), and
        // descending into it would register skills that live outside the
        // managed root. Skip it so enumeration matches the resolver.
        if !entry.file_type().map(|t| t.is_dir()).unwrap_or(false) {
            continue;
        }
        // A first-level directory that carries its own SKILL.md is a
        // top-level skill, not a category. The mount serves it (and its
        // whole subtree) as a flat skill, so descending into it here would
        // register `skill/subdir` as a phantom nested skill and diverge
        // from mount discovery. Uses the shared no-follow regular-file
        // marker so store, mount, and resolver agree on what a Skill is.
        if skillfs_core::store::has_regular_skill_md(&entry.path()) {
            continue;
        }
        let cat_entries = match std::fs::read_dir(entry.path()) {
            Ok(e) => e,
            Err(_) => continue,
        };
        for child in cat_entries.flatten() {
            let Ok(child_name) = child.file_name().into_string() else {
                continue;
            };
            // No-follow: a symlinked nested entry is never a managed skill.
            if !child.file_type().map(|t| t.is_dir()).unwrap_or(false) {
                continue;
            }
            if skillfs_core::store::has_regular_skill_md(&child.path()) {
                leaves.push(format!("{}/{}", name, child_name));
            }
        }
    }
    leaves
}

/// Enumerate top-level Hermes skills under `source_root`.
///
/// A top-level skill is a non-management directory directly under the
/// source root that contains its own `SKILL.md`. Real Hermes workspaces
/// mix these flat skills with categorized nested skills, so activation
/// discovery must cover both.
pub fn enumerate_hermes_top_level_skills(source_root: &Path) -> Vec<String> {
    use crate::path::is_hermes_management_path;

    let mut skills = Vec::new();
    let entries = match std::fs::read_dir(source_root) {
        Ok(e) => e,
        Err(_) => return skills,
    };
    for entry in entries.flatten() {
        // A non-UTF-8 name has no resolvable skill id: the resolver rejects a
        // non-UTF-8 path component (`invalid_canonical_path`), so enumerating
        // one would register an id the mount can never serve. Two distinct
        // names would also collapse onto the same replacement character.
        let Ok(name) = entry.file_name().into_string() else {
            continue;
        };
        if is_hermes_management_path(&name) || name.starts_with('.') {
            continue;
        }
        // No-follow: a symlinked top-level entry is not a managed skill.
        if !entry.file_type().map(|t| t.is_dir()).unwrap_or(false) {
            continue;
        }
        if skillfs_core::store::has_regular_skill_md(&entry.path()) {
            skills.push(name);
        }
    }
    skills
}

/// Enumerate every activatable Hermes skill id under `source_root`:
/// top-level skills (`skill`) and categorized nested skills
/// (`category/skill`).
///
/// This mirrors exactly what the FUSE mount treats as a skill — top-level
/// directories with `SKILL.md` become flat skills, and second-level
/// directories with `SKILL.md` become nested skills — so activation
/// bootstrap consumes the same set the mount exposes and cannot diverge.
pub fn enumerate_hermes_skill_ids(source_root: &Path) -> Vec<String> {
    let mut ids = enumerate_hermes_top_level_skills(source_root);
    ids.extend(enumerate_hermes_skill_leaves(source_root));
    ids
}

/// Load activation state for every skill in `skill_names` and install
/// into the given resolver. Errors are non-fatal: each failing skill is
/// mapped to hidden with a diagnostic log line.
///
/// This is the startup entry point. It does NOT re-read on every FUSE
/// read — the resolver is populated once and updated only by explicit
/// refresh (a later package).
pub fn bootstrap_activation(
    source_root: &Path,
    skill_names: &[String],
    resolver: &super::active::ActiveSkillResolver,
) -> Vec<(String, Result<ActiveTarget, ActivationError>)> {
    let mut results = Vec::with_capacity(skill_names.len());
    for name in skill_names {
        let skill_dir = resolver.skill_dir_under(source_root, name);
        let outcome = load_activation_prefer_xattr_under_root(source_root, &skill_dir);
        let target = match &outcome {
            Ok(t) => t.clone(),
            Err(e) => fail_safe_hidden(e),
        };
        resolver.set(name.clone(), target);
        results.push((name.clone(), outcome));
    }
    results
}

#[cfg(test)]
mod tests {
    use super::*;

    // ─────────────────────────────────────────────────────────────────────
    // ActivationRecord parsing
    // ─────────────────────────────────────────────────────────────────────

    #[test]
    fn parses_valid_snapshot_target() {
        let json = r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#;
        let r = ActivationRecord::from_json_str(json).unwrap();
        assert_eq!(r.schema_version, 1);
        assert_eq!(
            r.target,
            Some(PathBuf::from(".skill-meta/versions/v000001.snapshot"))
        );
    }

    #[test]
    fn parses_null_target_as_hidden() {
        let json = r#"{"schemaVersion": 1, "target": null}"#;
        let r = ActivationRecord::from_json_str(json).unwrap();
        assert!(r.target.is_none());
    }

    #[test]
    fn rejects_absent_target_field() {
        let json = r#"{"schemaVersion": 1}"#;
        let err = ActivationRecord::from_json_str(json).unwrap_err();
        assert!(matches!(err, ActivationError::InvalidJson { .. }));
        assert!(
            err.to_string().contains("target"),
            "error should mention 'target': {err}"
        );
    }

    #[test]
    fn rejects_unsupported_schema_version() {
        let json = r#"{"schemaVersion": 2, "target": null}"#;
        let err = ActivationRecord::from_json_str(json).unwrap_err();
        assert!(matches!(err, ActivationError::UnsupportedSchema { .. }));
    }

    #[test]
    fn rejects_string_schema_version() {
        let json = r#"{"schemaVersion": "1", "target": null}"#;
        let err = ActivationRecord::from_json_str(json).unwrap_err();
        assert!(matches!(err, ActivationError::UnsupportedSchema { .. }));
    }

    #[test]
    fn rejects_missing_schema_version() {
        let json = r#"{"target": null}"#;
        let err = ActivationRecord::from_json_str(json).unwrap_err();
        assert!(matches!(err, ActivationError::InvalidJson { .. }));
    }

    #[test]
    fn rejects_malformed_json() {
        let err = ActivationRecord::from_json_str("not json").unwrap_err();
        assert!(matches!(err, ActivationError::InvalidJson { .. }));
    }

    #[test]
    fn rejects_non_string_target() {
        let json = r#"{"schemaVersion": 1, "target": 42}"#;
        let err = ActivationRecord::from_json_str(json).unwrap_err();
        assert!(matches!(err, ActivationError::InvalidTarget { .. }));
    }

    // ─────────────────────────────────────────────────────────────────────
    // Target path validation
    // ─────────────────────────────────────────────────────────────────────

    #[test]
    fn rejects_empty_target() {
        let json = r#"{"schemaVersion": 1, "target": ""}"#;
        let err = ActivationRecord::from_json_str(json).unwrap_err();
        assert!(matches!(err, ActivationError::InvalidTarget { .. }));
    }

    #[test]
    fn rejects_absolute_path() {
        let json = r#"{"schemaVersion": 1, "target": "/etc/passwd"}"#;
        let err = ActivationRecord::from_json_str(json).unwrap_err();
        assert!(matches!(err, ActivationError::InvalidTarget { .. }));
    }

    #[test]
    fn rejects_dotdot_traversal() {
        let json = r#"{"schemaVersion": 1, "target": ".skill-meta/versions/../../etc/passwd"}"#;
        let err = ActivationRecord::from_json_str(json).unwrap_err();
        assert!(matches!(err, ActivationError::InvalidTarget { .. }));
    }

    #[test]
    fn rejects_noncanonical_snapshot_paths() {
        for target in [
            ".skill-meta/versions/./v1.snapshot",
            ".skill-meta/./versions/v1.snapshot",
            ".skill-meta//versions/v1.snapshot",
            ".skill-meta/versions/v1.snapshot/",
            ".skill-meta/versions/v1.snapshot/.",
        ] {
            assert!(
                matches!(
                    validate_activation_target(target),
                    Err(ActivationError::InvalidTarget { .. })
                ),
                "{target}"
            );
        }
    }

    #[test]
    fn rejects_wrong_prefix() {
        let json = r#"{"schemaVersion": 1, "target": "scripts/v000001.snapshot"}"#;
        let err = ActivationRecord::from_json_str(json).unwrap_err();
        assert!(matches!(err, ActivationError::InvalidTarget { .. }));
    }

    #[test]
    fn rejects_bare_prefix() {
        let json = r#"{"schemaVersion": 1, "target": ".skill-meta/versions"}"#;
        let err = ActivationRecord::from_json_str(json).unwrap_err();
        assert!(matches!(err, ActivationError::InvalidTarget { .. }));
    }

    #[test]
    fn rejects_non_snapshot_suffix() {
        let json = r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.tar"}"#;
        let err = ActivationRecord::from_json_str(json).unwrap_err();
        assert!(matches!(err, ActivationError::InvalidTarget { .. }));
    }

    #[test]
    fn rejects_extra_components_after_snapshot() {
        let json =
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot/extra"}"#;
        let err = ActivationRecord::from_json_str(json).unwrap_err();
        assert!(matches!(err, ActivationError::InvalidTarget { .. }));
    }

    #[test]
    fn rejects_nul_in_target() {
        let target_with_nul = ".skill-meta/versions/v\0.snapshot";
        let json = serde_json::json!({"schemaVersion": 1, "target": target_with_nul});
        let err = ActivationRecord::from_json_str(&json.to_string()).unwrap_err();
        assert!(matches!(err, ActivationError::InvalidTarget { .. }));
    }

    // ─────────────────────────────────────────────────────────────────────
    // resolve_activation (needs filesystem)
    // ─────────────────────────────────────────────────────────────────────

    #[test]
    fn resolve_null_target_yields_hidden() {
        let dir = tempfile::tempdir().unwrap();
        let record = ActivationRecord {
            schema_version: 1,
            target: None,
        };
        let target = resolve_activation(dir.path(), &record).unwrap();
        assert!(matches!(target, ActiveTarget::Hidden { .. }));
    }

    #[test]
    fn resolve_valid_snapshot_yields_snapshot_target() {
        let dir = tempfile::tempdir().unwrap();
        let snap = dir.path().join(".skill-meta/versions/v000001.snapshot");
        std::fs::create_dir_all(&snap).unwrap();

        let record = ActivationRecord {
            schema_version: 1,
            target: Some(PathBuf::from(".skill-meta/versions/v000001.snapshot")),
        };
        let target = resolve_activation(dir.path(), &record).unwrap();
        match target {
            ActiveTarget::Snapshot {
                snapshot_dir,
                version,
            } => {
                assert_eq!(snapshot_dir, snap);
                assert_eq!(version, "v000001.snapshot");
            }
            other => panic!("expected Snapshot, got {other:?}"),
        }
    }

    #[test]
    fn resolve_missing_snapshot_returns_error() {
        let dir = tempfile::tempdir().unwrap();
        let record = ActivationRecord {
            schema_version: 1,
            target: Some(PathBuf::from(".skill-meta/versions/v000001.snapshot")),
        };
        let err = resolve_activation(dir.path(), &record).unwrap_err();
        assert!(matches!(err, ActivationError::SnapshotNotFound { .. }));
    }

    #[test]
    fn resolve_snapshot_file_not_dir_returns_error() {
        let dir = tempfile::tempdir().unwrap();
        let versions = dir.path().join(".skill-meta/versions");
        std::fs::create_dir_all(&versions).unwrap();
        std::fs::write(versions.join("v000001.snapshot"), "not a directory").unwrap();

        let record = ActivationRecord {
            schema_version: 1,
            target: Some(PathBuf::from(".skill-meta/versions/v000001.snapshot")),
        };
        let err = resolve_activation(dir.path(), &record).unwrap_err();
        assert!(
            matches!(err, ActivationError::SnapshotNotDirectory { .. }),
            "expected SnapshotNotDirectory, got {err:?}"
        );
    }

    // ─────────────────────────────────────────────────────────────────────
    // load_activation (end-to-end)
    // ─────────────────────────────────────────────────────────────────────

    #[test]
    fn load_missing_activation_file_returns_io_error() {
        let dir = tempfile::tempdir().unwrap();
        let err = load_activation(dir.path()).unwrap_err();
        assert!(matches!(err, ActivationError::Io(_)));
    }

    #[test]
    fn load_valid_hidden_activation() {
        let dir = tempfile::tempdir().unwrap();
        let meta = dir.path().join(".skill-meta");
        std::fs::create_dir_all(&meta).unwrap();
        std::fs::write(
            meta.join("activation.json"),
            r#"{"schemaVersion": 1, "target": null}"#,
        )
        .unwrap();

        let target = load_activation(dir.path()).unwrap();
        assert!(matches!(target, ActiveTarget::Hidden { .. }));
    }

    #[test]
    fn load_valid_snapshot_activation() {
        let dir = tempfile::tempdir().unwrap();
        let snap = dir.path().join(".skill-meta/versions/v000001.snapshot");
        std::fs::create_dir_all(&snap).unwrap();
        std::fs::write(
            dir.path().join(".skill-meta/activation.json"),
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#,
        )
        .unwrap();

        let target = load_activation(dir.path()).unwrap();
        match target {
            ActiveTarget::Snapshot { version, .. } => {
                assert_eq!(version, "v000001.snapshot");
            }
            other => panic!("expected Snapshot, got {other:?}"),
        }
    }

    // ─────────────────────────────────────────────────────────────────────
    // fail_safe_hidden
    // ─────────────────────────────────────────────────────────────────────

    #[test]
    fn fail_safe_hidden_produces_hidden_target() {
        let err = ActivationError::InvalidTarget {
            reason: "test".to_string(),
        };
        let target = fail_safe_hidden(&err);
        match target {
            ActiveTarget::Hidden { reason } => {
                assert!(reason.contains("fail-safe"));
                assert!(reason.contains("test"));
            }
            other => panic!("expected Hidden, got {other:?}"),
        }
    }

    // ─────────────────────────────────────────────────────────────────────
    // ActivationMode
    // ─────────────────────────────────────────────────────────────────────

    #[test]
    fn activation_mode_round_trip() {
        assert_eq!(ActivationMode::parse("off"), Some(ActivationMode::Off));
        assert_eq!(ActivationMode::parse("file"), Some(ActivationMode::File));
        assert_eq!(ActivationMode::parse("bogus"), None);
        assert_eq!(ActivationMode::Off.as_str(), "off");
        assert_eq!(ActivationMode::File.as_str(), "file");
    }

    #[test]
    fn activation_mode_default_is_off() {
        assert_eq!(ActivationMode::default(), ActivationMode::Off);
    }

    // ─────────────────────────────────────────────────────────────────────
    // bootstrap_activation
    // ─────────────────────────────────────────────────────────────────────

    #[test]
    fn bootstrap_installs_valid_and_hides_invalid() {
        use super::super::active::ActiveSkillResolver;

        let dir = tempfile::tempdir().unwrap();

        // Skill with a valid snapshot activation.
        let alpha = dir.path().join("alpha");
        std::fs::create_dir_all(alpha.join(".skill-meta/versions/v000001.snapshot")).unwrap();
        std::fs::write(
            alpha.join(".skill-meta/activation.json"),
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#,
        )
        .unwrap();

        // Skill with invalid activation (bad JSON).
        let beta = dir.path().join("beta");
        std::fs::create_dir_all(beta.join(".skill-meta")).unwrap();
        std::fs::write(beta.join(".skill-meta/activation.json"), "not json").unwrap();

        // Skill with no activation file.
        let gamma = dir.path().join("gamma");
        std::fs::create_dir_all(&gamma).unwrap();

        let resolver = ActiveSkillResolver::new(dir.path());
        let names: Vec<String> = vec!["alpha".to_string(), "beta".to_string(), "gamma".to_string()];
        let results = bootstrap_activation(dir.path(), &names, &resolver);

        assert!(results[0].1.is_ok());
        assert!(results[1].1.is_err());
        assert!(results[2].1.is_err());

        assert!(matches!(
            resolver.get("alpha"),
            Some(ActiveTarget::Snapshot { .. })
        ));
        assert!(matches!(
            resolver.get("beta"),
            Some(ActiveTarget::Hidden { .. })
        ));
        assert!(matches!(
            resolver.get("gamma"),
            Some(ActiveTarget::Hidden { .. })
        ));
    }

    // ─────────────────────────────────────────────────────────────────────
    // enumerate_hermes_skill_leaves + bootstrap_activation with nested ids
    // ─────────────────────────────────────────────────────────────────────

    #[test]
    fn enumerate_hermes_skill_leaves_finds_nested_skills() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();

        // Management paths — should be skipped.
        std::fs::create_dir_all(root.join(".hub")).unwrap();
        std::fs::write(root.join(".bundled_manifest"), "").unwrap();

        // Category with two skill leaves.
        let notes = root.join("apple/apple-notes");
        std::fs::create_dir_all(&notes).unwrap();
        std::fs::write(notes.join("SKILL.md"), "---\nname: n\n---\n").unwrap();

        let music = root.join("apple/apple-music");
        std::fs::create_dir_all(&music).unwrap();
        std::fs::write(music.join("SKILL.md"), "---\nname: m\n---\n").unwrap();

        // Non-skill subdir (no SKILL.md) — should be skipped.
        std::fs::create_dir_all(root.join("apple/docs")).unwrap();

        // Dot-prefixed dir — should be skipped.
        std::fs::create_dir_all(root.join(".git/objects")).unwrap();

        let mut leaves = enumerate_hermes_skill_leaves(root);
        leaves.sort();
        assert_eq!(
            leaves,
            vec!["apple/apple-music", "apple/apple-notes"],
            "must enumerate only dirs with SKILL.md, got: {:?}",
            leaves
        );
    }

    #[test]
    fn enumerate_hermes_rejects_symlink_category_and_nested_and_top_level() {
        // Symlinked categories, symlinked nested skills, and symlinked
        // top-level skills all live outside the managed root once resolved,
        // and the resolver rejects symlinked components with O_NOFOLLOW.
        // Enumeration must skip them so it never registers an activatable id
        // the resolver would refuse to resolve.
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        let outside = tempfile::tempdir().unwrap();

        // Real category + nested skill (must be enumerated).
        let real_nested = root.join("cat/realnested");
        std::fs::create_dir_all(&real_nested).unwrap();
        std::fs::write(real_nested.join("SKILL.md"), "---\nname: rn\n---\n").unwrap();

        // Symlinked nested skill under the real category (must be skipped).
        let out_skill = outside.path().join("out-skill");
        std::fs::create_dir(&out_skill).unwrap();
        std::fs::write(out_skill.join("SKILL.md"), "---\nname: os\n---\n").unwrap();
        std::os::unix::fs::symlink(&out_skill, root.join("cat/linknested")).unwrap();

        // Symlinked category (must not be descended).
        let out_cat = outside.path().join("out-cat");
        let out_cat_child = out_cat.join("child");
        std::fs::create_dir_all(&out_cat_child).unwrap();
        std::fs::write(out_cat_child.join("SKILL.md"), "---\nname: oc\n---\n").unwrap();
        std::os::unix::fs::symlink(&out_cat, root.join("linkcat")).unwrap();

        // Symlinked top-level skill (must be skipped).
        let out_top = outside.path().join("out-top");
        std::fs::create_dir(&out_top).unwrap();
        std::fs::write(out_top.join("SKILL.md"), "---\nname: ot\n---\n").unwrap();
        std::os::unix::fs::symlink(&out_top, root.join("linktop")).unwrap();

        let mut leaves = enumerate_hermes_skill_leaves(root);
        leaves.sort();
        assert_eq!(
            leaves,
            vec!["cat/realnested"],
            "only the real nested skill may be enumerated, got: {leaves:?}"
        );

        let top = enumerate_hermes_top_level_skills(root);
        assert!(
            !top.iter().any(|s| s == "linktop"),
            "a symlinked top-level skill must not be enumerated, got: {top:?}"
        );

        let ids = enumerate_hermes_skill_ids(root);
        assert!(
            !ids.iter()
                .any(|i| i == "linktop" || i == "linkcat/child" || i == "cat/linknested"),
            "no symlinked category/nested/top-level id may appear, got: {ids:?}"
        );
    }

    #[test]
    fn enumerate_hermes_skips_non_utf8_names() {
        // A non-UTF-8 directory name has no resolvable skill id: the canonical
        // resolver rejects a non-UTF-8 path component, so enumeration must not
        // report one the mount can never serve. Two such names would also
        // collapse onto the same replacement character.
        use std::ffi::OsStr;
        use std::os::unix::ffi::OsStrExt as _;

        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();

        // UTF-8 skills that must stay enumerated.
        let real_top = root.join("realtop");
        std::fs::create_dir_all(&real_top).unwrap();
        std::fs::write(real_top.join("SKILL.md"), "---\nname: rt\n---\n").unwrap();

        let real_nested = root.join("cat/realnested");
        std::fs::create_dir_all(&real_nested).unwrap();
        std::fs::write(real_nested.join("SKILL.md"), "---\nname: rn\n---\n").unwrap();

        // Top-level skill whose name is not valid UTF-8.
        let bad_top = root.join(OsStr::from_bytes(b"badtop\xff"));
        std::fs::create_dir_all(&bad_top).unwrap();
        std::fs::write(bad_top.join("SKILL.md"), "---\nname: bt\n---\n").unwrap();

        // Two nested skills under one category whose names differ only in the
        // invalid byte, so a lossy name maps both onto the same id.
        let bad_nested_a = root.join("cat").join(OsStr::from_bytes(b"bad\xff"));
        let bad_nested_b = root.join("cat").join(OsStr::from_bytes(b"bad\xfe"));
        std::fs::create_dir_all(&bad_nested_a).unwrap();
        std::fs::create_dir_all(&bad_nested_b).unwrap();
        std::fs::write(bad_nested_a.join("SKILL.md"), "---\nname: a\n---\n").unwrap();
        std::fs::write(bad_nested_b.join("SKILL.md"), "---\nname: b\n---\n").unwrap();

        // Category whose own name is not valid UTF-8.
        let bad_cat = root.join(OsStr::from_bytes(b"badcat\xfd")).join("child");
        std::fs::create_dir_all(&bad_cat).unwrap();
        std::fs::write(bad_cat.join("SKILL.md"), "---\nname: bc\n---\n").unwrap();

        let mut leaves = enumerate_hermes_skill_leaves(root);
        leaves.sort();
        assert_eq!(
            leaves,
            vec!["cat/realnested"],
            "a non-UTF-8 category or nested name must not be enumerated, got: {leaves:?}"
        );

        let mut top = enumerate_hermes_top_level_skills(root);
        top.sort();
        assert_eq!(
            top,
            vec!["realtop"],
            "a non-UTF-8 top-level name must not be enumerated, got: {top:?}"
        );

        let mut ids = enumerate_hermes_skill_ids(root);
        ids.sort();
        assert_eq!(
            ids,
            vec!["cat/realnested", "realtop"],
            "only resolvable ids may be enumerated, got: {ids:?}"
        );
    }

    #[test]
    fn bootstrap_activation_with_hermes_nested_id() {
        use super::super::active::ActiveSkillResolver;

        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();

        // Create a nested skill with a valid activation file.
        let skill = root.join("apple/apple-notes");
        std::fs::create_dir_all(skill.join(".skill-meta/versions/v000001.snapshot")).unwrap();
        std::fs::write(
            skill.join(".skill-meta/activation.json"),
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#,
        )
        .unwrap();

        // Create another nested skill with hidden activation.
        let hidden = root.join("apple/apple-music");
        std::fs::create_dir_all(hidden.join(".skill-meta")).unwrap();
        std::fs::write(
            hidden.join(".skill-meta/activation.json"),
            r#"{"schemaVersion": 1, "target": null}"#,
        )
        .unwrap();

        let resolver = ActiveSkillResolver::new(root);
        let names = vec![
            "apple/apple-notes".to_string(),
            "apple/apple-music".to_string(),
        ];
        let results = bootstrap_activation(root, &names, &resolver);

        assert!(results[0].1.is_ok(), "apple/apple-notes must load");
        assert!(results[1].1.is_ok(), "apple/apple-music must load");

        assert!(
            matches!(
                resolver.get("apple/apple-notes"),
                Some(ActiveTarget::Snapshot { .. })
            ),
            "apple/apple-notes must be snapshot"
        );
        assert!(
            matches!(
                resolver.get("apple/apple-music"),
                Some(ActiveTarget::Hidden { .. })
            ),
            "apple/apple-music must be hidden"
        );
    }

    // ─────────────────────────────────────────────────────────────────────
    // A2: load_activation_prefer_xattr
    // ─────────────────────────────────────────────────────────────────────

    /// Helper: probe whether user xattrs work on the given directory.
    fn user_xattr_supported(dir: &Path) -> bool {
        use std::os::unix::ffi::OsStrExt;
        let c_path = match CString::new(dir.as_os_str().as_bytes()) {
            Ok(c) => c,
            Err(_) => return false,
        };
        let c_name = match CString::new("user.skillfs.probe") {
            Ok(c) => c,
            Err(_) => return false,
        };
        let rc = unsafe {
            libc::lsetxattr(
                c_path.as_ptr(),
                c_name.as_ptr(),
                b"1".as_ptr() as *const libc::c_void,
                1,
                0,
            )
        };
        if rc != 0 {
            return false;
        }
        unsafe {
            libc::lremovexattr(c_path.as_ptr(), c_name.as_ptr());
        }
        true
    }

    /// Helper: set the activation xattr on a directory.
    fn set_activation_xattr(dir: &Path, value: &str) {
        use std::os::unix::ffi::OsStrExt;
        let c_path = CString::new(dir.as_os_str().as_bytes()).unwrap();
        let c_name = CString::new(ACTIVATION_XATTR).unwrap();
        let rc = unsafe {
            libc::lsetxattr(
                c_path.as_ptr(),
                c_name.as_ptr(),
                value.as_ptr() as *const libc::c_void,
                value.len(),
                0,
            )
        };
        assert_eq!(
            rc,
            0,
            "lsetxattr failed: {}",
            std::io::Error::last_os_error()
        );
    }

    /// Helper: find an xattr-capable temp root (same strategy as
    /// `posix_xattr_tests`).
    fn xattr_capable_tempdir() -> Option<tempfile::TempDir> {
        let mut candidates: Vec<PathBuf> = Vec::new();
        if let Ok(env_path) = std::env::var("SKILLFS_XATTR_TEST_ROOT") {
            if !env_path.is_empty() {
                candidates.push(PathBuf::from(env_path));
            }
        }
        // Walk up from CARGO_MANIFEST_DIR to find the workspace root.
        let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        for ancestor in manifest_dir.ancestors() {
            if ancestor.join("Cargo.lock").exists() {
                candidates.push(ancestor.join("target").join("xattr-tests"));
                break;
            }
        }
        if let Some(home) = std::env::var_os("HOME") {
            let mut path = PathBuf::from(home);
            path.push(".cache");
            path.push("skillfs-xattr-tests");
            candidates.push(path);
        }

        for cand in candidates {
            if std::fs::create_dir_all(&cand).is_err() {
                continue;
            }
            let td = match tempfile::Builder::new()
                .prefix("a2-unit-")
                .tempdir_in(&cand)
            {
                Ok(d) => d,
                Err(_) => continue,
            };
            if user_xattr_supported(td.path()) {
                return Some(td);
            }
        }
        None
    }

    #[test]
    fn prefer_xattr_json_only_still_works() {
        let dir = tempfile::tempdir().unwrap();
        let snap = dir.path().join(".skill-meta/versions/v000001.snapshot");
        std::fs::create_dir_all(&snap).unwrap();
        std::fs::write(
            dir.path().join(ACTIVATION_FILE),
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#,
        )
        .unwrap();

        let target = load_activation_prefer_xattr(dir.path()).unwrap();
        match target {
            ActiveTarget::Snapshot { version, .. } => assert_eq!(version, "v000001.snapshot"),
            other => panic!("expected Snapshot, got {other:?}"),
        }
    }

    #[test]
    fn prefer_xattr_json_only_hidden() {
        let dir = tempfile::tempdir().unwrap();
        let meta = dir.path().join(".skill-meta");
        std::fs::create_dir_all(&meta).unwrap();
        std::fs::write(
            meta.join("activation.json"),
            r#"{"schemaVersion": 1, "target": null}"#,
        )
        .unwrap();

        let target = load_activation_prefer_xattr(dir.path()).unwrap();
        assert!(matches!(target, ActiveTarget::Hidden { .. }));
    }

    #[test]
    fn prefer_xattr_missing_everything_returns_io_error() {
        let dir = tempfile::tempdir().unwrap();
        let err = load_activation_prefer_xattr(dir.path()).unwrap_err();
        assert!(matches!(err, ActivationError::Io(_)));
    }

    #[test]
    fn prefer_xattr_xattr_only_works() {
        let td = match xattr_capable_tempdir() {
            Some(d) => d,
            None => {
                eprintln!("SKIP: no xattr-capable filesystem for A2 xattr-only test");
                return;
            }
        };
        let dir = td.path();
        std::fs::create_dir_all(dir.join(".skill-meta/versions/v000001.snapshot")).unwrap();
        set_activation_xattr(
            dir,
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#,
        );

        let target = load_activation_prefer_xattr(dir).unwrap();
        match target {
            ActiveTarget::Snapshot { version, .. } => assert_eq!(version, "v000001.snapshot"),
            other => panic!("expected Snapshot from xattr-only, got {other:?}"),
        }
    }

    #[test]
    fn prefer_xattr_xattr_missing_falls_back_to_json() {
        let td = match xattr_capable_tempdir() {
            Some(d) => d,
            None => {
                eprintln!("SKIP: no xattr-capable filesystem for A2 fallback test");
                return;
            }
        };
        let dir = td.path();
        std::fs::create_dir_all(dir.join(".skill-meta/versions/v000001.snapshot")).unwrap();
        // No xattr set, only activation.json.
        std::fs::write(
            dir.join(ACTIVATION_FILE),
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#,
        )
        .unwrap();

        let target = load_activation_prefer_xattr(dir).unwrap();
        match target {
            ActiveTarget::Snapshot { version, .. } => assert_eq!(version, "v000001.snapshot"),
            other => panic!("expected Snapshot from json fallback, got {other:?}"),
        }
    }

    #[test]
    fn prefer_xattr_invalid_xattr_hides_even_if_json_valid() {
        let td = match xattr_capable_tempdir() {
            Some(d) => d,
            None => {
                eprintln!("SKIP: no xattr-capable filesystem for A2 invalid-xattr test");
                return;
            }
        };
        let dir = td.path();
        std::fs::create_dir_all(dir.join(".skill-meta/versions/v000001.snapshot")).unwrap();
        // Valid activation.json.
        std::fs::write(
            dir.join(ACTIVATION_FILE),
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#,
        )
        .unwrap();
        // Invalid xattr (not JSON).
        set_activation_xattr(dir, "not valid json");

        let err = load_activation_prefer_xattr(dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::XattrInvalid { .. }),
            "expected XattrInvalid, got {err:?}"
        );
        let target = fail_safe_hidden(&err);
        assert!(matches!(target, ActiveTarget::Hidden { .. }));
    }

    #[test]
    fn prefer_xattr_mismatch_hides() {
        let td = match xattr_capable_tempdir() {
            Some(d) => d,
            None => {
                eprintln!("SKIP: no xattr-capable filesystem for A2 mismatch test");
                return;
            }
        };
        let dir = td.path();
        std::fs::create_dir_all(dir.join(".skill-meta/versions/v000001.snapshot")).unwrap();
        std::fs::create_dir_all(dir.join(".skill-meta/versions/v000002.snapshot")).unwrap();

        // xattr points to v000001, json points to v000002.
        set_activation_xattr(
            dir,
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#,
        );
        std::fs::write(
            dir.join(ACTIVATION_FILE),
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000002.snapshot"}"#,
        )
        .unwrap();

        let err = load_activation_prefer_xattr(dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::XattrJsonMismatch { .. }),
            "expected XattrJsonMismatch, got {err:?}"
        );
    }

    #[test]
    fn prefer_xattr_agreement_uses_xattr() {
        let td = match xattr_capable_tempdir() {
            Some(d) => d,
            None => {
                eprintln!("SKIP: no xattr-capable filesystem for A2 agreement test");
                return;
            }
        };
        let dir = td.path();
        std::fs::create_dir_all(dir.join(".skill-meta/versions/v000001.snapshot")).unwrap();

        let payload = r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#;
        set_activation_xattr(dir, payload);
        std::fs::write(dir.join(ACTIVATION_FILE), payload).unwrap();

        let target = load_activation_prefer_xattr(dir).unwrap();
        match target {
            ActiveTarget::Snapshot { version, .. } => assert_eq!(version, "v000001.snapshot"),
            other => panic!("expected Snapshot, got {other:?}"),
        }
    }

    #[test]
    fn prefer_xattr_xattr_null_json_missing_yields_hidden() {
        let td = match xattr_capable_tempdir() {
            Some(d) => d,
            None => {
                eprintln!("SKIP: no xattr-capable filesystem for A2 xattr-null test");
                return;
            }
        };
        let dir = td.path();
        set_activation_xattr(dir, r#"{"schemaVersion": 1, "target": null}"#);

        let target = load_activation_prefer_xattr(dir).unwrap();
        assert!(matches!(target, ActiveTarget::Hidden { .. }));
    }

    #[test]
    fn prefer_xattr_xattr_valid_json_invalid_uses_xattr() {
        let td = match xattr_capable_tempdir() {
            Some(d) => d,
            None => {
                eprintln!("SKIP: no xattr-capable filesystem for A2 xattr-valid-json-invalid test");
                return;
            }
        };
        let dir = td.path();
        std::fs::create_dir_all(dir.join(".skill-meta/versions/v000001.snapshot")).unwrap();

        set_activation_xattr(
            dir,
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#,
        );
        // Write invalid JSON to activation.json — xattr is valid, so
        // the json parse failure is ignored and xattr wins.
        let meta = dir.join(".skill-meta");
        std::fs::create_dir_all(&meta).unwrap();
        std::fs::write(meta.join("activation.json"), "INVALID").unwrap();

        let target = load_activation_prefer_xattr(dir).unwrap();
        match target {
            ActiveTarget::Snapshot { version, .. } => assert_eq!(version, "v000001.snapshot"),
            other => panic!("expected Snapshot from xattr (json invalid), got {other:?}"),
        }
    }

    #[test]
    fn activation_xattr_constant_value() {
        assert_eq!(ACTIVATION_XATTR, "user.agent_sec.skill_ledger.activation");
    }

    #[test]
    fn read_activation_xattr_absent_on_bare_dir() {
        let dir = tempfile::tempdir().unwrap();
        let outcome = read_activation_xattr(dir.path());
        assert!(
            matches!(
                outcome,
                XattrReadOutcome::Absent | XattrReadOutcome::OsError(_)
            ),
            "expected Absent or OsError on bare dir, got {outcome:?}"
        );
    }

    #[test]
    fn xattr_invalid_error_display() {
        let err = ActivationError::XattrInvalid {
            reason: "bad payload".to_string(),
        };
        let msg = err.to_string();
        assert!(msg.contains("xattr invalid"), "got: {msg}");
        assert!(msg.contains("bad payload"), "got: {msg}");
    }

    #[test]
    fn xattr_json_mismatch_error_display() {
        let err = ActivationError::XattrJsonMismatch {
            xattr_target: Some(PathBuf::from(".skill-meta/versions/v000001.snapshot")),
            json_target: Some(PathBuf::from(".skill-meta/versions/v000002.snapshot")),
        };
        let msg = err.to_string();
        assert!(msg.contains("mismatch"), "got: {msg}");
        assert!(msg.contains("v000001"), "got: {msg}");
        assert!(msg.contains("v000002"), "got: {msg}");
    }

    #[test]
    fn xattr_read_error_display() {
        let err = ActivationError::XattrReadError {
            errno: libc::EACCES,
        };
        let msg = err.to_string();
        assert!(msg.contains("xattr read failed"), "got: {msg}");
        assert!(msg.contains(&libc::EACCES.to_string()), "got: {msg}");
    }

    #[test]
    fn xattr_read_error_does_not_fallback() {
        let td = match xattr_capable_tempdir() {
            Some(d) => d,
            None => {
                eprintln!("SKIP: no xattr-capable filesystem for xattr-read-error test");
                return;
            }
        };
        let dir = td.path();
        std::fs::create_dir_all(dir.join(".skill-meta/versions/v000001.snapshot")).unwrap();
        // Valid activation.json exists — but if xattr read returns an
        // unexpected OsError, we must NOT fall back to it.
        std::fs::write(
            dir.join(ACTIVATION_FILE),
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#,
        )
        .unwrap();

        // We can't easily induce EACCES on lgetxattr in a unit test
        // without privilege manipulation, but we can verify the
        // XattrReadError variant round-trips through fail_safe_hidden.
        let err = ActivationError::XattrReadError { errno: libc::EIO };
        let target = fail_safe_hidden(&err);
        assert!(
            matches!(target, ActiveTarget::Hidden { .. }),
            "XattrReadError must produce hidden, got {target:?}"
        );
    }

    #[test]
    fn classify_xattr_errno_absent_vs_unexpected() {
        // ENODATA, ENOTSUP, EOPNOTSUPP => Absent (fallback ok)
        assert!(matches!(
            classify_xattr_errno(libc::ENODATA),
            XattrReadOutcome::Absent
        ));
        assert!(matches!(
            classify_xattr_errno(libc::ENOTSUP),
            XattrReadOutcome::Absent
        ));
        assert!(matches!(
            classify_xattr_errno(libc::EOPNOTSUPP),
            XattrReadOutcome::Absent
        ));

        // Everything else => OsError (fail-safe hidden)
        assert!(matches!(
            classify_xattr_errno(libc::EACCES),
            XattrReadOutcome::OsError(libc::EACCES)
        ));
        assert!(matches!(
            classify_xattr_errno(libc::EIO),
            XattrReadOutcome::OsError(libc::EIO)
        ));
        assert!(matches!(
            classify_xattr_errno(libc::ERANGE),
            XattrReadOutcome::OsError(libc::ERANGE)
        ));
        assert!(matches!(
            classify_xattr_errno(libc::EPERM),
            XattrReadOutcome::OsError(libc::EPERM)
        ));
    }

    // ─────────────────────────────────────────────────────────────────────
    // Symlink & containment hardening
    // ─────────────────────────────────────────────────────────────────────

    #[test]
    fn resolve_rejects_snapshot_symlink_pointing_to_live_skill_or_meta() {
        let dir = tempfile::tempdir().unwrap();
        let versions = dir.path().join(".skill-meta/versions");
        std::fs::create_dir_all(&versions).unwrap();
        let live_sub = dir.path().join("scripts");
        std::fs::create_dir_all(&live_sub).unwrap();

        // Intra-skill symlinks: live skill root, `.skill-meta`, and a live subdir.
        for (name, target) in [
            ("v000001.snapshot", "../.."),
            ("v000002.snapshot", ".."),
            ("v000003.snapshot", "../../scripts"),
        ] {
            std::os::unix::fs::symlink(target, versions.join(name)).unwrap();
            let record = ActivationRecord {
                schema_version: 1,
                target: Some(PathBuf::from(format!(".skill-meta/versions/{name}"))),
            };
            let err = resolve_activation(dir.path(), &record).unwrap_err();
            assert!(
                matches!(err, ActivationError::SnapshotEscapesSkillDir { .. }),
                "intra-skill symlink '{name} -> {target}' must be rejected, got {err:?}"
            );
        }
    }

    #[test]
    fn resolve_rejects_snapshot_symlink_pointing_outside_or_dangling() {
        let dir = tempfile::tempdir().unwrap();
        let outside = tempfile::tempdir().unwrap();
        let versions = dir.path().join(".skill-meta/versions");
        std::fs::create_dir_all(&versions).unwrap();

        std::os::unix::fs::symlink(outside.path(), versions.join("v000001.snapshot")).unwrap();
        let outside_rec = ActivationRecord {
            schema_version: 1,
            target: Some(PathBuf::from(".skill-meta/versions/v000001.snapshot")),
        };
        assert!(matches!(
            resolve_activation(dir.path(), &outside_rec),
            Err(ActivationError::SnapshotEscapesSkillDir { .. })
        ));

        std::os::unix::fs::symlink("missing-target", versions.join("v000002.snapshot")).unwrap();
        let dangling_rec = ActivationRecord {
            schema_version: 1,
            target: Some(PathBuf::from(".skill-meta/versions/v000002.snapshot")),
        };
        assert!(matches!(
            resolve_activation(dir.path(), &dangling_rec),
            Err(ActivationError::SnapshotEscapesSkillDir { .. })
        ));
    }

    #[test]
    fn resolve_rejects_symlinked_meta_versions_and_skill_dir() {
        let dir = tempfile::tempdir().unwrap();
        let real_dir = dir.path().join("real");
        std::fs::create_dir_all(real_dir.join(".skill-meta/versions/v000001.snapshot")).unwrap();

        let record = ActivationRecord {
            schema_version: 1,
            target: Some(PathBuf::from(".skill-meta/versions/v000001.snapshot")),
        };

        // Symlinked `skill_dir` itself.
        let linked_skill = dir.path().join("linked-skill");
        std::os::unix::fs::symlink(&real_dir, &linked_skill).unwrap();
        assert!(matches!(
            resolve_activation(&linked_skill, &record),
            Err(ActivationError::SnapshotEscapesSkillDir { .. })
        ));

        // Symlinked `.skill-meta` pointing to a sibling live subdir.
        let skill_meta_link = dir.path().join("skill-meta-link");
        std::fs::create_dir_all(skill_meta_link.join("live/versions/v000001.snapshot")).unwrap();
        std::os::unix::fs::symlink("live", skill_meta_link.join(".skill-meta")).unwrap();
        assert!(matches!(
            resolve_activation(&skill_meta_link, &record),
            Err(ActivationError::SnapshotEscapesSkillDir { .. })
        ));

        // Symlinked `.skill-meta/versions` pointing to a live subdir inside `skill_dir`.
        let skill_versions_link = dir.path().join("skill-versions-link");
        std::fs::create_dir_all(skill_versions_link.join(".skill-meta")).unwrap();
        std::fs::create_dir_all(skill_versions_link.join("live/v000001.snapshot")).unwrap();
        std::os::unix::fs::symlink("../live", skill_versions_link.join(".skill-meta/versions"))
            .unwrap();
        assert!(matches!(
            resolve_activation(&skill_versions_link, &record),
            Err(ActivationError::SnapshotEscapesSkillDir { .. })
        ));
    }

    #[test]
    fn resolve_revalidates_manually_constructed_target_path() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(dir.path().join("live")).unwrap();

        for target in [".", "live", ".skill-meta", ".skill-meta/versions/../live"] {
            let record = ActivationRecord {
                schema_version: 1,
                target: Some(PathBuf::from(target)),
            };
            assert!(
                matches!(
                    resolve_activation(dir.path(), &record),
                    Err(ActivationError::InvalidTarget { .. })
                ),
                "manually constructed target '{target}' must fail validation"
            );
        }
    }

    #[test]
    fn load_activation_rejects_symlinked_meta_or_activation_json() {
        let dir = tempfile::tempdir().unwrap();
        let outside = tempfile::tempdir().unwrap();
        let valid_json =
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#;
        let outside_json = outside.path().join("activation.json");
        std::fs::write(&outside_json, valid_json).unwrap();

        // Symlinked `activation.json` inside a real `.skill-meta`.
        let skill_a = dir.path().join("skill-a");
        std::fs::create_dir_all(skill_a.join(".skill-meta/versions/v000001.snapshot")).unwrap();
        std::os::unix::fs::symlink(&outside_json, skill_a.join(".skill-meta/activation.json"))
            .unwrap();
        let err = load_activation(&skill_a).unwrap_err();
        assert!(
            matches!(err, ActivationError::UnsafeActivationFile { .. }),
            "symlinked activation.json must fail with UnsafeActivationFile, got {err:?}"
        );

        // Symlinked `.skill-meta` directory.
        let skill_b = dir.path().join("skill-b");
        std::fs::create_dir_all(&skill_b).unwrap();
        std::os::unix::fs::symlink(outside.path(), skill_b.join(".skill-meta")).unwrap();
        let err = load_activation(&skill_b).unwrap_err();
        assert!(
            matches!(err, ActivationError::UnsafeActivationFile { .. }),
            "symlinked .skill-meta must fail with UnsafeActivationFile, got {err:?}"
        );

        // FIFO at `.skill-meta/activation.json` must fail immediately without blocking.
        let skill_c = dir.path().join("skill-c");
        std::fs::create_dir_all(skill_c.join(".skill-meta")).unwrap();
        let fifo = skill_c.join(".skill-meta/activation.json");
        let c_fifo = CString::new(fifo.as_os_str().as_encoded_bytes()).unwrap();
        assert_eq!(unsafe { libc::mkfifo(c_fifo.as_ptr(), 0o600) }, 0);
        let err = load_activation(&skill_c).unwrap_err();
        assert!(
            matches!(err, ActivationError::UnsafeActivationFile { .. }),
            "FIFO activation.json must fail with UnsafeActivationFile, got {err:?}"
        );
    }

    #[test]
    fn poll_reload_hides_existing_snapshot_when_activation_becomes_symlink_or_fifo() {
        use std::sync::Arc;
        use std::time::Duration;

        use super::super::activation_reload::{
            ActivationFreshness, ActivationReloadController, ReloadOutcome,
        };
        use super::super::active::ActiveSkillResolver;

        let source = tempfile::tempdir().unwrap();
        let outside = tempfile::tempdir().unwrap();
        let valid_snapshot_json =
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#;

        let seed_active_snapshot = |name: &str| {
            let skill_dir = source.path().join(name);
            let snap = skill_dir.join(".skill-meta/versions/v000001.snapshot");
            std::fs::create_dir_all(&snap).unwrap();
            std::fs::write(
                skill_dir.join(".skill-meta/activation.json"),
                valid_snapshot_json,
            )
            .unwrap();
            let resolver = Arc::new(ActiveSkillResolver::new(source.path().to_path_buf()));
            let initial = load_activation(&skill_dir).unwrap();
            assert!(matches!(initial, ActiveTarget::Snapshot { .. }));
            resolver.set(name.to_string(), initial);
            let controller = ActivationReloadController::new(
                source.path().to_path_buf(),
                Arc::clone(&resolver),
                Duration::from_millis(10),
                Duration::from_millis(300),
            );
            let baseline = controller.snapshot_freshness(name);
            (skill_dir, resolver, controller, baseline)
        };

        // Case 1: activation.json replaced with a symlink to a fresh null-target file.
        let (skill_sym, resolver_sym, controller_sym, baseline_sym) =
            seed_active_snapshot("skill-symlink");
        let outside_null = outside.path().join("null-activation.json");
        let sym_path = skill_sym.join(".skill-meta/activation.json");
        std::fs::remove_file(&sym_path).unwrap();
        std::os::unix::fs::symlink(&outside_null, &sym_path).unwrap();
        loop {
            std::thread::sleep(Duration::from_millis(15));
            std::fs::write(&outside_null, r#"{"schemaVersion": 1, "target": null}"#).unwrap();
            if baseline_sym.has_advanced(&ActivationFreshness::snapshot(&skill_sym)) {
                break;
            }
        }
        let outcome = controller_sym.poll_reload_skill("skill-symlink", baseline_sym);
        assert!(
            matches!(outcome, ReloadOutcome::FailSafeHidden { .. }),
            "symlinked activation.json must fail-safe hide during poll reload, got {outcome:?}"
        );
        assert!(
            matches!(
                resolver_sym.get("skill-symlink"),
                Some(ActiveTarget::Hidden { .. })
            ),
            "existing Snapshot mapping must be replaced with Hidden"
        );

        // Case 2: activation.json replaced with a fresh FIFO (must not block or time out).
        let (skill_fifo, resolver_fifo, controller_fifo, baseline_fifo) =
            seed_active_snapshot("skill-fifo");
        let fifo_path = skill_fifo.join(".skill-meta/activation.json");
        let c_fifo = CString::new(fifo_path.as_os_str().as_encoded_bytes()).unwrap();
        loop {
            std::thread::sleep(Duration::from_millis(15));
            let _ = std::fs::remove_file(&fifo_path);
            assert_eq!(unsafe { libc::mkfifo(c_fifo.as_ptr(), 0o600) }, 0);
            if baseline_fifo.has_advanced(&ActivationFreshness::snapshot(&skill_fifo)) {
                break;
            }
        }
        let outcome = controller_fifo.poll_reload_skill("skill-fifo", baseline_fifo);
        assert!(
            matches!(outcome, ReloadOutcome::FailSafeHidden { .. }),
            "FIFO activation.json must fail-safe hide during poll reload, got {outcome:?}"
        );
        assert!(
            matches!(
                resolver_fifo.get("skill-fifo"),
                Some(ActiveTarget::Hidden { .. })
            ),
            "existing Snapshot mapping must be replaced with Hidden on FIFO"
        );

        // Case 3: `.skill-meta` itself replaced with a symlink to a fresh directory.
        let (skill_meta_sym, resolver_meta_sym, controller_meta_sym, baseline_meta_sym) =
            seed_active_snapshot("skill-meta-symlink");
        let outside_meta = outside.path().join("meta-dir");
        std::fs::create_dir_all(&outside_meta).unwrap();
        std::fs::remove_dir_all(skill_meta_sym.join(".skill-meta")).unwrap();
        std::os::unix::fs::symlink(&outside_meta, skill_meta_sym.join(".skill-meta")).unwrap();
        loop {
            std::thread::sleep(Duration::from_millis(15));
            std::fs::write(
                outside_meta.join("activation.json"),
                r#"{"schemaVersion": 1, "target": null}"#,
            )
            .unwrap();
            if baseline_meta_sym.has_advanced(&ActivationFreshness::snapshot(&skill_meta_sym)) {
                break;
            }
        }
        let outcome =
            controller_meta_sym.poll_reload_skill("skill-meta-symlink", baseline_meta_sym);
        assert!(
            matches!(outcome, ReloadOutcome::FailSafeHidden { .. }),
            "symlinked .skill-meta must fail-safe hide during poll reload, got {outcome:?}"
        );
        assert!(
            matches!(
                resolver_meta_sym.get("skill-meta-symlink"),
                Some(ActiveTarget::Hidden { .. })
            ),
            "existing Snapshot mapping must be replaced with Hidden on symlinked .skill-meta"
        );
    }

    #[test]
    fn bootstrap_and_reload_reject_symlinked_intermediate_category_under_source_root() {
        use std::sync::Arc;
        use std::time::Duration;

        use super::super::activation_reload::{ActivationReloadController, ReloadOutcome};
        use super::super::active::ActiveSkillResolver;

        let source = tempfile::tempdir().unwrap();
        let outside = tempfile::tempdir().unwrap();
        let valid_json =
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#;

        // Seed a real categorized Hermes skill under source_root.
        let real_skill = source.path().join("cat/demo");
        std::fs::create_dir_all(real_skill.join(".skill-meta/versions/v000001.snapshot")).unwrap();
        std::fs::write(real_skill.join("SKILL.md"), "---\nname: demo\n---\n").unwrap();
        std::fs::write(real_skill.join(".skill-meta/activation.json"), valid_json).unwrap();

        // Seed an attacker-controlled outside category with a valid activation record & snapshot.
        let evil_skill = outside.path().join("demo");
        std::fs::create_dir_all(evil_skill.join(".skill-meta/versions/v000001.snapshot")).unwrap();
        std::fs::write(evil_skill.join("SKILL.md"), "---\nname: demo\n---\n").unwrap();
        std::fs::write(evil_skill.join(".skill-meta/activation.json"), valid_json).unwrap();

        // Swap the intermediate `<category>` directory to a symlink pointing outside source_root.
        std::fs::remove_dir_all(source.path().join("cat")).unwrap();
        std::os::unix::fs::symlink(outside.path(), source.path().join("cat")).unwrap();

        // 1. Startup bootstrap must fail-safe hide instead of loading outside's snapshot.
        let resolver = Arc::new(ActiveSkillResolver::new(source.path().to_path_buf()));
        let results = bootstrap_activation(source.path(), &["cat/demo".to_string()], &resolver);
        assert!(
            results[0].1.is_err(),
            "bootstrap_activation must reject symlinked category, got {:?}",
            results[0].1
        );
        assert!(
            matches!(resolver.get("cat/demo"), Some(ActiveTarget::Hidden { .. })),
            "symlinked category must be installed as Hidden"
        );

        // 2. Reload controller must also fail-safe hide.
        let controller = ActivationReloadController::new(
            source.path().to_path_buf(),
            Arc::clone(&resolver),
            Duration::from_millis(10),
            Duration::from_millis(200),
        );
        let outcome = controller.reload_skill_once("cat/demo");
        assert!(
            matches!(outcome, ReloadOutcome::FailSafeHidden { .. }),
            "reload_skill_once must fail-safe hide symlinked category, got {outcome:?}"
        );

        // 3. Direct under-root loader rejects out-of-root paths and works through
        // a symlinked source_root alias while still rejecting symlinked categories.
        let alias = tempfile::tempdir().unwrap();
        let root_alias = alias.path().join("source-alias");
        std::os::unix::fs::symlink(source.path(), &root_alias).unwrap();

        let err =
            load_activation_prefer_xattr_under_root(&root_alias, &root_alias.join("cat/demo"))
                .unwrap_err();
        assert!(
            matches!(err, ActivationError::UnsafeActivationFile { .. }),
            "symlinked category under root alias must fail with UnsafeActivationFile, got {err:?}"
        );

        let err = load_activation_prefer_xattr_under_root(source.path(), &evil_skill).unwrap_err();
        assert!(
            matches!(err, ActivationError::SnapshotEscapesSkillDir { .. }),
            "out-of-root skill_dir must fail with SnapshotEscapesSkillDir, got {err:?}"
        );

        let real_under_alias = source.path().join("real-cat/demo");
        std::fs::create_dir_all(real_under_alias.join(".skill-meta/versions/v000001.snapshot"))
            .unwrap();
        std::fs::write(
            real_under_alias.join(".skill-meta/activation.json"),
            valid_json,
        )
        .unwrap();
        let target =
            load_activation_prefer_xattr_under_root(&root_alias, &root_alias.join("real-cat/demo"))
                .unwrap();
        assert!(
            matches!(target, ActiveTarget::Snapshot { ref version, .. } if version == "v000001.snapshot"),
            "real skill under symlinked source_root alias must load cleanly, got {target:?}"
        );
    }

    #[test]
    fn poll_reload_hides_existing_snapshot_when_intermediate_category_becomes_symlink() {
        use std::sync::Arc;
        use std::time::Duration;

        use super::super::activation_reload::{ActivationReloadController, ReloadOutcome};
        use super::super::active::ActiveSkillResolver;

        let source = tempfile::tempdir().unwrap();
        let outside = tempfile::tempdir().unwrap();
        let valid_json =
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#;

        // Create outside directory FIRST so its timestamps are older than source.
        let evil_skill = outside.path().join("demo");
        std::fs::create_dir_all(evil_skill.join(".skill-meta/versions/v000001.snapshot")).unwrap();
        std::fs::write(evil_skill.join(".skill-meta/activation.json"), valid_json).unwrap();

        std::thread::sleep(Duration::from_millis(20));

        let real_skill = source.path().join("cat/demo");
        std::fs::create_dir_all(real_skill.join(".skill-meta/versions/v000001.snapshot")).unwrap();
        std::fs::write(real_skill.join(".skill-meta/activation.json"), valid_json).unwrap();

        let resolver = Arc::new(ActiveSkillResolver::new(source.path().to_path_buf()));
        let results = bootstrap_activation(source.path(), &["cat/demo".to_string()], &resolver);
        assert!(matches!(results[0].1, Ok(ActiveTarget::Snapshot { .. })));

        let controller = ActivationReloadController::new(
            source.path().to_path_buf(),
            Arc::clone(&resolver),
            Duration::from_millis(10),
            Duration::from_millis(250),
        );
        let baseline = controller.snapshot_freshness("cat/demo");
        assert!(!baseline.is_unsafe_path());

        // Replace `cat` with a symlink pointing at the older outside directory.
        std::fs::remove_dir_all(source.path().join("cat")).unwrap();
        std::os::unix::fs::symlink(outside.path(), source.path().join("cat")).unwrap();

        let current = controller.snapshot_freshness("cat/demo");
        assert!(current.is_unsafe_path());
        assert!(baseline.has_advanced(&current));

        let outcome = controller.poll_reload_skill("cat/demo", baseline);
        assert!(
            matches!(outcome, ReloadOutcome::FailSafeHidden { .. }),
            "poll_reload_skill must fail-safe hide symlinked category, got {outcome:?}"
        );
        assert!(matches!(
            resolver.get("cat/demo"),
            Some(ActiveTarget::Hidden { .. })
        ));
    }

    #[test]
    fn prefer_xattr_under_root_rejects_symlinked_activation_json_even_with_valid_xattr() {
        let td = match xattr_capable_tempdir() {
            Some(d) => d,
            None => {
                eprintln!("SKIP: no xattr-capable filesystem for symlinked activation.json test");
                return;
            }
        };
        let outside = tempfile::tempdir().unwrap();
        let valid_json =
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#;
        let skill_dir = td.path().join("cat/demo");
        std::fs::create_dir_all(skill_dir.join(".skill-meta/versions/v000001.snapshot")).unwrap();
        set_activation_xattr(&skill_dir, valid_json);

        let outside_json = outside.path().join("activation.json");
        std::fs::write(&outside_json, valid_json).unwrap();
        std::os::unix::fs::symlink(&outside_json, skill_dir.join(".skill-meta/activation.json"))
            .unwrap();

        let err = load_activation_prefer_xattr_under_root(td.path(), &skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::UnsafeActivationFile { .. }),
            "symlinked activation.json must fail-safe even with valid xattr, got {err:?}"
        );
    }

    #[test]
    fn nofollow_rejects_trailing_slash_symlink_and_unreadable_non_regular_activation_json() {
        use std::os::unix::fs::PermissionsExt;

        let source = tempfile::tempdir().unwrap();
        let outside = tempfile::tempdir().unwrap();
        let valid_json =
            r#"{"schemaVersion": 1, "target": ".skill-meta/versions/v000001.snapshot"}"#;

        // 1. Trailing slash on a symlinked skill_dir must still be rejected by O_NOFOLLOW.
        let evil_skill = outside.path().join("demo");
        std::fs::create_dir_all(evil_skill.join(".skill-meta/versions/v000001.snapshot")).unwrap();
        std::fs::write(evil_skill.join(".skill-meta/activation.json"), valid_json).unwrap();
        let sym_skill = source.path().join("sym-demo");
        std::os::unix::fs::symlink(&evil_skill, &sym_skill).unwrap();
        let sym_with_slash = PathBuf::from(format!("{}/", sym_skill.display()));

        assert!(matches!(
            load_activation(&sym_with_slash),
            Err(ActivationError::UnsafeActivationFile { .. })
        ));
        assert!(matches!(
            load_activation_prefer_xattr(&sym_with_slash),
            Err(ActivationError::UnsafeActivationFile { .. })
        ));
        assert!(
            super::super::activation_reload::ActivationFreshness::snapshot(&sym_with_slash)
                .is_unsafe_path()
        );

        // 2. Non-regular activation.json (directory with mode 0o000) maps to UnsafeActivationFile.
        let dir_skill = source.path().join("dir-act");
        let act_path = dir_skill.join(".skill-meta/activation.json");
        std::fs::create_dir_all(&act_path).unwrap();
        std::fs::set_permissions(&act_path, std::fs::Permissions::from_mode(0o000)).unwrap();

        let result = load_activation_prefer_xattr_under_root(source.path(), &dir_skill);
        // Restore permissions before tempdir cleanup.
        let _ = std::fs::set_permissions(&act_path, std::fs::Permissions::from_mode(0o700));
        assert!(
            matches!(result, Err(ActivationError::UnsafeActivationFile { .. })),
            "directory activation.json with mode 0o000 must map to UnsafeActivationFile, got {result:?}"
        );
    }
}
