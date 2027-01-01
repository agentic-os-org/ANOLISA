//! Path-boundary validation shared by install and uninstall.
//!
//! Both verbs need the same guarantee: a path the framework is about to
//! create or remove must live under an ANOLISA-owned root in the current
//! [`FsLayout`]. The check is intentionally double-layered because either
//! layer alone is bypassable:
//!
//!   * **Lexical** rejects `..` / `.` segments and requires `starts_with`
//!     one of the layout's owned roots. Defeats template outputs that
//!     resolve to `<root>/../etc/passwd`.
//!   * **Canonical** walks `path`'s deepest existing ancestor through
//!     `canonicalize` and re-checks containment under canonical roots.
//!     Defeats symlink-in-ancestor escapes (e.g. someone planting
//!     `<bin_dir>/escape -> /etc`).
//!
//! Install uses this before write; uninstall uses it before backup +
//! `remove_file`. Without this symmetry, a forged `installed.toml`
//! claiming `owner = anolisa` for `/etc/shadow` could turn `uninstall`
//! into an arbitrary-delete primitive — install rejects writes to that
//! path, but uninstall would happily walk the path-from-state through
//! to `fs::remove_file`. Sharing this module keeps the two surfaces in
//! lockstep when the rules tighten.

use std::path::{Component, Path, PathBuf};

use anolisa_platform::fs_layout::FsLayout;

/// Reasons a path may be rejected by [`validate_owned_path`].
#[derive(Debug, thiserror::Error, PartialEq, Eq)]
pub enum PathBoundaryError {
    /// Path is outside every owned root in the current layout.
    #[error("path '{path}' is not under an ANOLISA-owned root")]
    External {
        /// Rejected path.
        path: PathBuf,
    },

    /// Path contains traversal segments even if it would later canonicalize
    /// back under an owned root.
    #[error("path '{path}' contains a '.' or '..' segment — refusing to operate via traversal")]
    Traversal {
        /// Rejected path.
        path: PathBuf,
    },
}

/// The set of layout-owned roots. Anything else is "third-party" or
/// "filesystem at large" and must not be created or deleted by the
/// framework.
pub fn lexical_roots(layout: &FsLayout) -> Vec<&Path> {
    vec![
        layout.bin_dir.as_path(),
        layout.etc_dir.as_path(),
        layout.state_dir.as_path(),
        layout.lib_dir.as_path(),
        layout.libexec_dir.as_path(),
        layout.datadir.as_path(),
        layout.log_dir.as_path(),
        layout.cache_dir.as_path(),
        // systemd unit dirs are owned so contracts can place units via
        // `{unitdir}`/`{userunitdir}` and uninstall removes them again.
        // In system mode these sit outside the `/usr/local/share/anolisa`
        // tree (`/usr/local/lib/systemd/{system,user}`); in user mode the
        // user-unit dir (`~/.config/systemd/user`) is outside `etc_dir`
        // (`~/.config/anolisa`) — so both must be listed explicitly.
        layout.systemd_unit_dir.as_path(),
        layout.systemd_user_unit_dir.as_path(),
    ]
}

/// Reject `path` unless it lives under one of `layout`'s owned roots,
/// both lexically and after canonicalising the deepest existing
/// ancestor. See module-level docs for why both layers are needed.
pub fn validate_owned_path(layout: &FsLayout, path: &Path) -> Result<(), PathBoundaryError> {
    for component in path.components() {
        if matches!(component, Component::ParentDir | Component::CurDir) {
            return Err(PathBoundaryError::Traversal {
                path: path.to_path_buf(),
            });
        }
    }
    let lex_roots = lexical_roots(layout);
    if !lex_roots.iter().any(|root| path.starts_with(root)) {
        return Err(PathBoundaryError::External {
            path: path.to_path_buf(),
        });
    }
    let Some(canonical_dest) = canonicalize_nearest_existing(path) else {
        return Err(PathBoundaryError::External {
            path: path.to_path_buf(),
        });
    };
    let canonical_roots: Vec<PathBuf> = lex_roots
        .iter()
        .filter_map(|r| canonicalize_nearest_existing(r))
        .collect();
    if canonical_roots.is_empty()
        || !canonical_roots
            .iter()
            .any(|r| canonical_dest.starts_with(r))
    {
        return Err(PathBoundaryError::External {
            path: path.to_path_buf(),
        });
    }
    Ok(())
}

/// Maximum number of symbolic link hops followed by [`canonicalize_nearest_existing`]
/// before treating the path as a symlink cycle (matches POSIX `SYMLOOP_MAX`).
const MAX_SYMLINK_HOPS: usize = 40;

#[derive(Debug, Clone)]
enum OwnedComponent {
    Prefix(std::ffi::OsString),
    RootDir,
    CurDir,
    ParentDir,
    Normal(std::ffi::OsString),
}

fn collect_components(path: &Path) -> Vec<OwnedComponent> {
    path.components()
        .map(|component| match component {
            Component::Prefix(prefix) => OwnedComponent::Prefix(prefix.as_os_str().to_os_string()),
            Component::RootDir => OwnedComponent::RootDir,
            Component::CurDir => OwnedComponent::CurDir,
            Component::ParentDir => OwnedComponent::ParentDir,
            Component::Normal(segment) => OwnedComponent::Normal(segment.to_os_string()),
        })
        .collect()
}

/// Resolve `p` component-by-component from the root, expanding every existing
/// symbolic link (including dangling symlinks) and normalizing `.` / `..`
/// segments while keeping non-existent tail components attached.
///
/// Returns `None` on symlink loops (exceeding `MAX_SYMLINK_HOPS`) or
/// unreadable path components so boundary callers fail closed.
pub fn canonicalize_nearest_existing(p: &Path) -> Option<PathBuf> {
    let mut pending = std::collections::VecDeque::new();
    if p.is_absolute() {
        pending.extend(collect_components(p));
    } else {
        let cwd = std::env::current_dir().ok()?;
        pending.extend(collect_components(&cwd));
        pending.extend(collect_components(p));
    }

    let mut resolved = PathBuf::new();
    let mut symlink_hops = 0usize;

    while let Some(component) = pending.pop_front() {
        match component {
            OwnedComponent::Prefix(prefix) => {
                resolved.clear();
                resolved.push(prefix);
            }
            OwnedComponent::RootDir => {
                resolved.push(Component::RootDir.as_os_str());
            }
            OwnedComponent::CurDir => {}
            OwnedComponent::ParentDir => {
                if matches!(
                    resolved.components().next_back(),
                    Some(Component::Normal(_))
                ) {
                    resolved.pop();
                }
            }
            OwnedComponent::Normal(segment) => {
                resolved.push(&segment);
                match std::fs::symlink_metadata(&resolved) {
                    Ok(meta) if meta.file_type().is_symlink() => {
                        if pending.is_empty() {
                            match std::fs::metadata(&resolved) {
                                Ok(_) => {}
                                // A dangling leaf symlink has no existing target to
                                // escape to; keep the link path under its canonical
                                // parent so install/uninstall can inspect or unlink
                                // the link entry itself (e.g., reporting DestExists).
                                Err(err) if err.kind() == std::io::ErrorKind::NotFound => continue,
                                // Symlink loops (ELOOP) or unreadable targets fail closed.
                                Err(_) => return None,
                            }
                        }
                        symlink_hops += 1;
                        if symlink_hops > MAX_SYMLINK_HOPS {
                            return None;
                        }
                        let target = std::fs::read_link(&resolved).ok()?;
                        if target.is_absolute() {
                            resolved.clear();
                        } else {
                            resolved.pop();
                        }
                        for target_comp in collect_components(&target).into_iter().rev() {
                            pending.push_front(target_comp);
                        }
                    }
                    Ok(_) => {}
                    Err(err)
                        if matches!(
                            err.kind(),
                            std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
                        ) => {}
                    Err(_) => return None,
                }
            }
        }
    }

    (!resolved.as_os_str().is_empty()).then_some(resolved)
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    fn fixture(prefix: &Path) -> FsLayout {
        FsLayout::system(Some(prefix.to_path_buf()))
    }

    #[test]
    fn rejects_path_outside_all_roots() {
        let tmp = tempdir().unwrap();
        let layout = fixture(tmp.path());
        let escape = PathBuf::from("/etc/shadow");
        let err = validate_owned_path(&layout, &escape).expect_err("must reject");
        assert!(matches!(err, PathBoundaryError::External { .. }));
    }

    #[test]
    fn rejects_traversal_segment_even_under_a_root() {
        let tmp = tempdir().unwrap();
        let layout = fixture(tmp.path());
        let dest = layout.bin_dir.join("..").join("escape");
        let err = validate_owned_path(&layout, &dest).expect_err("must reject");
        assert!(matches!(err, PathBoundaryError::Traversal { .. }));
    }

    #[test]
    fn accepts_clean_path_under_bin_dir() {
        let tmp = tempdir().unwrap();
        let layout = fixture(tmp.path());
        std::fs::create_dir_all(&layout.bin_dir).unwrap();
        let dest = layout.bin_dir.join("agentsight");
        validate_owned_path(&layout, &dest).expect("clean path must accept");
    }

    #[test]
    fn accepts_unit_targets_under_systemd_dirs() {
        // `{unitdir}`/`{userunitdir}` targets must be owned so contracts can
        // place (and uninstall can remove) systemd units.
        let tmp = tempdir().unwrap();
        let layout = fixture(tmp.path());
        std::fs::create_dir_all(&layout.systemd_unit_dir).unwrap();
        std::fs::create_dir_all(&layout.systemd_user_unit_dir).unwrap();
        validate_owned_path(&layout, &layout.systemd_unit_dir.join("agentsight.service"))
            .expect("system unit target must accept");
        validate_owned_path(
            &layout,
            &layout.systemd_user_unit_dir.join("anolisa-memory@.service"),
        )
        .expect("user unit target must accept");
    }

    #[test]
    #[cfg(unix)]
    fn rejects_symlink_in_ancestor_pointing_outside() {
        // bin_dir/escape -> <outside>, dest = bin_dir/escape/x. Lexical
        // starts_with passes (literally under bin_dir), but canonical
        // resolution follows the symlink and the canonical dest escapes.
        let tmp = tempdir().unwrap();
        let outside = tempdir().unwrap();
        let layout = fixture(tmp.path());
        std::fs::create_dir_all(&layout.bin_dir).unwrap();
        let escape_link = layout.bin_dir.join("escape");
        std::os::unix::fs::symlink(outside.path(), &escape_link).unwrap();
        let dest = escape_link.join("x");
        let err = validate_owned_path(&layout, &dest).expect_err("must reject");
        assert!(matches!(err, PathBoundaryError::External { .. }));
    }

    #[test]
    #[cfg(unix)]
    fn rejects_live_symlink_at_leaf_pointing_outside() {
        let tmp = tempdir().unwrap();
        let outside = tempdir().unwrap();
        let outside_file = outside.path().join("target");
        std::fs::write(&outside_file, b"secret").unwrap();
        let layout = fixture(tmp.path());
        std::fs::create_dir_all(&layout.bin_dir).unwrap();
        let escape_link = layout.bin_dir.join("agentsight");
        std::os::unix::fs::symlink(&outside_file, &escape_link).unwrap();
        let err = validate_owned_path(&layout, &escape_link).expect_err("must reject");
        assert!(matches!(err, PathBoundaryError::External { .. }));
    }

    #[test]
    #[cfg(unix)]
    fn rejects_dangling_symlink_in_ancestor_pointing_outside() {
        let tmp = tempdir().unwrap();
        let outside = tempdir().unwrap();
        let layout = fixture(tmp.path());
        std::fs::create_dir_all(&layout.bin_dir).unwrap();
        let escape_link = layout.bin_dir.join("escape");
        std::os::unix::fs::symlink(outside.path().join("missing_dir"), &escape_link).unwrap();
        let dest = escape_link.join("payload");
        let err = validate_owned_path(&layout, &dest).expect_err("must reject");
        assert!(matches!(err, PathBoundaryError::External { .. }));
    }

    #[test]
    #[cfg(unix)]
    fn rejects_relative_dangling_symlink_in_ancestor_escaping_root() {
        let tmp = tempdir().unwrap();
        let layout = fixture(tmp.path());
        std::fs::create_dir_all(&layout.bin_dir).unwrap();
        let escape_link = layout.bin_dir.join("escape");
        // Missing intermediate segment followed by `..` segments that climb
        // out of the owned root into a sibling outside directory.
        std::os::unix::fs::symlink("missing_sub/../../../outside_dir", &escape_link).unwrap();
        let dest = escape_link.join("payload");
        let err = validate_owned_path(&layout, &dest).expect_err("must reject");
        assert!(matches!(err, PathBoundaryError::External { .. }));
    }

    #[test]
    #[cfg(unix)]
    fn rejects_symlink_cycle_at_leaf_and_in_ancestor() {
        let tmp = tempdir().unwrap();
        let layout = fixture(tmp.path());
        std::fs::create_dir_all(&layout.bin_dir).unwrap();
        let link_a = layout.bin_dir.join("loop_a");
        let link_b = layout.bin_dir.join("loop_b");
        std::os::unix::fs::symlink(&link_b, &link_a).unwrap();
        std::os::unix::fs::symlink(&link_a, &link_b).unwrap();
        let leaf_err = validate_owned_path(&layout, &link_a).expect_err("must reject leaf cycle");
        assert!(matches!(leaf_err, PathBoundaryError::External { .. }));
        let anc_err = validate_owned_path(&layout, &link_a.join("payload"))
            .expect_err("must reject ancestor cycle");
        assert!(matches!(anc_err, PathBoundaryError::External { .. }));
    }

    #[test]
    #[cfg(unix)]
    fn accepts_dangling_symlink_in_ancestor_staying_inside_owned_roots() {
        let tmp = tempdir().unwrap();
        let layout = fixture(tmp.path());
        std::fs::create_dir_all(&layout.bin_dir).unwrap();
        let link = layout.bin_dir.join("sub");
        std::os::unix::fs::symlink(layout.bin_dir.join("future_dir"), &link).unwrap();
        validate_owned_path(&layout, &link.join("payload"))
            .expect("in-root dangling ancestor link must accept");
    }
}
