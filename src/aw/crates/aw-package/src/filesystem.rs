//! Owned filesystem validation and locks for AW configuration publication.

#[cfg(test)]
pub(crate) use crate::store::filesystem::lock;
pub(crate) use crate::store::filesystem::{
    absolute, owned_directory, parent, shared_lock, write_private,
};

use std::{os::unix::fs::MetadataExt, path::Path};

/// Check one path component before following links or publishing files.
/// Callers must check every component, including the leaf.
pub fn is_reserved_state_entry(entry: &Path, state: &Path) -> bool {
    let Some(name) = entry.file_name().and_then(|name| name.to_str()) else {
        return false;
    };
    let reserved = matches!(
        name,
        "aw.sock"
            | aw_config::service_paths::SEMANTIC_SOCKET
            | ".aw.tmp"
            | ".io.tmp"
            | "service.log"
            | "service.lock"
            | "launch.lock"
            | "journal"
    ) || name
        .strip_prefix("config-")
        .and_then(|rest| rest.strip_suffix(".yaml"))
        .is_some_and(|revision| crate::store::description::sha256(revision).is_ok());
    reserved
        && entry
            .parent()
            .is_some_and(|parent| same_directory(parent, state))
}

fn same_directory(parent: &Path, state: &Path) -> bool {
    // Preserve reservations for paths that do not exist yet.
    if parent == state {
        return true;
    }
    // Bind mounts share directory identity even when canonical paths differ.
    // Leave inaccessible state to startup, which can allow native fallback.
    let (Ok(parent), Ok(state)) = (parent.metadata(), state.metadata()) else {
        return false;
    };
    parent.dev() == state.dev() && parent.ino() == state.ino()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    #[test]
    fn reserved_entries_follow_parent_identity_even_before_publication() {
        let root = tempfile::tempdir().unwrap();
        let state = root.path().join("state");
        let alias = root.path().join("alias");
        assert!(is_reserved_state_entry(&state.join("journal"), &state));
        assert!(!is_reserved_state_entry(
            &root.path().join("journal"),
            &state
        ));
        std::fs::create_dir(&state).unwrap();
        symlink(&state, &alias).unwrap();
        for name in [
            "aw.sock",
            "io.sock",
            ".aw.tmp",
            ".io.tmp",
            "service.log",
            "service.lock",
            "launch.lock",
            "journal",
            &format!("config-{}.yaml", "0123456789abcdef".repeat(4)),
        ] {
            assert!(is_reserved_state_entry(&alias.join(name), &state), "{name}");
            assert!(
                !is_reserved_state_entry(&root.path().join(name), &state),
                "{name}"
            );
        }
        for name in [
            "settings.yaml",
            "config-prod.yaml",
            "journal.yaml",
            "other/service.log",
            &format!("config-{}.yaml.bak", "a".repeat(64)),
            &format!("config-{}.yaml", "a".repeat(63)),
            &format!("config-{}.yaml", "a".repeat(65)),
            &format!("config-{}.yaml", "A".repeat(64)),
            &format!("config-{}.yaml", "g".repeat(64)),
        ] {
            assert!(
                !is_reserved_state_entry(&alias.join(name), &state),
                "{name}"
            );
        }
    }
}
