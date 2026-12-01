//! Workspace ownership marker: only the transaction that recorded the nonce may
//! reclaim the workspace.

use super::claim::{empty_workspace, entry as claim_entry, identity_matches, Ownership};
use super::staging::{reclaim, regular, restore_scratch, staging_name, unlink};
use super::{cstring, directory, entries_in, identity_of, opened, rmdir};
use crate::store::Result;
use sha2::{Digest, Sha256};
use std::{ffi::OsStr, fs::File, path::Path};

/// Prefix of the workspace marker name; the encoded nonce follows it, so only
/// the transaction that recorded that nonce can create the file.
const WORKSPACE_MARKER_PREFIX: &str = ".aw-workspace-nonce.";

const WORKSPACE_NONCE_BYTES: usize = 32;

/// Draw the random bytes that become a workspace marker.
pub(in crate::store::transaction) fn new_workspace_nonce() -> Result<Vec<u8>> {
    let mut nonce = vec![0u8; WORKSPACE_NONCE_BYTES];
    // SAFETY: nonce is a live mutable buffer of exactly the requested length.
    let filled = unsafe { libc::getrandom(nonce.as_mut_ptr().cast(), nonce.len(), 0) };
    if filled != nonce.len() as isize {
        return Err(std::io::Error::last_os_error().into());
    }
    Ok(nonce)
}

/// The journal records this value instead of the raw marker bytes.
pub(in crate::store::transaction) fn workspace_nonce_hash(nonce: &[u8]) -> String {
    format!("{:x}", Sha256::digest(nonce))
}

/// True when the marker name still carries the nonce the journal recorded.
fn workspace_nonce_matches(recorded: &str, nonce: &[u8]) -> bool {
    recorded == workspace_nonce_hash(nonce)
}

fn marker_name(nonce: &[u8]) -> String {
    let mut name = String::with_capacity(WORKSPACE_MARKER_PREFIX.len() + 2 * nonce.len());
    name.push_str(WORKSPACE_MARKER_PREFIX);
    for byte in nonce {
        name.push_str(&format!("{byte:02x}"));
    }
    name
}

fn decode_hex(encoded: &str) -> Option<Vec<u8>> {
    if !encoded.len().is_multiple_of(2) {
        return None;
    }
    let mut bytes = Vec::with_capacity(encoded.len() / 2);
    let mut digits = encoded.bytes();
    while let (Some(high), Some(low)) = (digits.next(), digits.next()) {
        let high = (high as char).to_digit(16)?;
        let low = (low as char).to_digit(16)?;
        bytes.push((high * 16 + low) as u8);
    }
    Some(bytes)
}

/// The nonce encoded in a marker name, when `name` has the marker shape.
pub(in crate::store::transaction) fn workspace_marker_nonce(name: &OsStr) -> Option<Vec<u8>> {
    let encoded = name.to_str()?.strip_prefix(WORKSPACE_MARKER_PREFIX)?;
    let nonce = decode_hex(encoded)?;
    (nonce.len() == WORKSPACE_NONCE_BYTES).then_some(nonce)
}

/// Publish the marker without an intermediate name: exclusive creation keeps a
/// second writer out, and the encoded nonce in the name is the ownership proof
/// recovery compares against the journal.
pub(in crate::store::transaction) fn write_workspace_marker(
    workspace: &Path,
    nonce: &[u8],
) -> Result<()> {
    let directory = directory(workspace)?;
    let name = marker_name(nonce);
    let file = opened(
        &directory,
        OsStr::new(&name),
        libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL,
        0o600,
    )?;
    file.sync_all()?;
    drop(file);
    directory.sync_all()?;
    Ok(())
}

/// Remove the workspace only when its marker proves ownership by `recorded` and
/// every other entry is a staging name `owner` generates. Staging files go first
/// and the directory is synced before the marker is retired, so an interrupted
/// cleanup still leaves the marker the next pass needs. Unknown content is never
/// touched: the function reports `false` so the caller raises a conflict.
pub(in crate::store::transaction) fn clear_workspace(
    directory: &File,
    workspace: &Path,
    owner: &str,
    recorded: &str,
    expected: Option<(u64, u64)>,
    stages: &std::collections::BTreeSet<(u64, u64)>,
) -> Result<bool> {
    let actual = identity_of(directory)?;
    if !identity_matches((actual.dev, actual.ino), expected) {
        // A different directory sits at the path now; keep it and its entries.
        return Ok(false);
    }
    let first = entries_in(directory, workspace)?;
    if !first.is_empty() {
        let mut owned = false;
        for entry in &first {
            let Some(name) = entry.file_name() else {
                continue;
            };
            if !workspace_marker_nonce(name)
                .is_some_and(|nonce| workspace_nonce_matches(recorded, &nonce))
            {
                continue;
            }
            // The type is part of the proof: rejecting a non-regular marker only
            // after the restore would rename entries in a workspace we must not
            // touch, so the check happens before any name moves.
            if regular(directory, &cstring(name)?)? {
                owned = true;
                break;
            }
        }
        if !owned {
            // The marker is the ownership proof; without it the workspace stays.
            return Ok(false);
        }
    }
    // Ownership is established before any entry is renamed, so an interrupted
    // restore can only put back names this transaction generates.
    restore_scratch(directory, workspace, owner)?;
    let entries = entries_in(directory, workspace)?;
    if entries.is_empty() {
        // An empty workspace holds no bytes, but `rmdir` can only compare the
        // inode the caller recorded: without one the directory at the path may
        // be a replacement, so it stays and no name is moved.
        return match empty_workspace((actual.dev, actual.ino), expected) {
            // Only a recorded identity that still matches proves the empty
            // directory at the path is the one this transaction created.
            Ownership::Ours(_) => rmdir(workspace, Some(&actual)),
            _ => Ok(false),
        };
    }
    let mut staging = Vec::new();
    let mut marker = None;
    for entry in entries {
        let Some(name) = entry.file_name() else {
            return Ok(false);
        };
        if staging_name(name, owner) {
            let name = cstring(name)?;
            match claim_entry(directory, workspace, &name, owner, stages)? {
                // Recovery keeps the listed identity, so a name that changes
                // hands between this scan and the reclaim keeps its bytes.
                Ownership::Ours(identity) => staging.push((name, identity)),
                // A recorded conflict, a non-regular entry or a foreign name:
                // the workspace keeps its evidence and recovery reports it.
                Ownership::Conflict => return Ok(false),
                Ownership::Gone => continue,
            }
        } else if marker.is_none()
            && workspace_marker_nonce(name)
                .is_some_and(|nonce| workspace_nonce_matches(recorded, &nonce))
        {
            let name = cstring(name)?;
            if !regular(directory, &name)? {
                return Ok(false);
            }
            marker = Some(name);
        } else {
            return Ok(false);
        }
    }
    let Some(marker) = marker else {
        // The marker is the ownership proof; without it the workspace stays.
        return Ok(false);
    };
    for (name, identity) in &staging {
        if !reclaim(directory, workspace, name, *identity)? {
            return Ok(false);
        }
    }
    if !staging.is_empty() {
        directory.sync_all()?;
    }
    if !unlink(directory, &marker)? {
        return Ok(false);
    }
    directory.sync_all()?;
    rmdir(workspace, Some(&actual))
}

#[cfg(test)]
mod tests {
    use super::super::staging::STAGING_PREFIX;
    use super::*;
    use std::path::PathBuf;

    fn workspace_directory() -> (tempfile::TempDir, PathBuf) {
        let root = tempfile::tempdir_in("/tmp").expect("tempdir");
        let workspace = root.path().join("workspace");
        std::fs::create_dir(&workspace).expect("workspace");
        (root, workspace)
    }

    #[test]
    fn marker_names_round_trip_the_nonce_and_reject_foreign_shapes() {
        let nonce = vec![0xab; WORKSPACE_NONCE_BYTES];
        let name = marker_name(&nonce);
        assert!(name.starts_with(WORKSPACE_MARKER_PREFIX));
        assert_eq!(
            workspace_marker_nonce(OsStr::new(&name)),
            Some(nonce.clone())
        );
        assert!(workspace_nonce_matches(
            &workspace_nonce_hash(&nonce),
            &workspace_marker_nonce(OsStr::new(&name)).unwrap()
        ));
        assert_eq!(
            workspace_marker_nonce(OsStr::new(".aw-workspace-nonce.tmp")),
            None
        );
        assert_eq!(
            workspace_marker_nonce(OsStr::new(".aw-workspace-nonce.zz")),
            None
        );
        assert_eq!(
            workspace_marker_nonce(OsStr::new(".aw-workspace-nonce.abcd")),
            None
        );
    }

    #[test]
    fn clear_workspace_requires_the_recorded_marker() {
        use std::os::unix::fs::MetadataExt;

        let (_root, workspace) = workspace_directory();
        let nonce = vec![7u8; WORKSPACE_NONCE_BYTES];
        std::fs::write(workspace.join(marker_name(&nonce)), b"").expect("marker");
        let staged = workspace.join(format!("{STAGING_PREFIX}txn-1-0"));
        std::fs::write(&staged, b"stage").expect("stage");
        let metadata = std::fs::metadata(&staged).expect("staged");
        let stages = std::collections::BTreeSet::from([(metadata.dev(), metadata.ino())]);
        let directory = std::fs::File::open(&workspace).expect("workspace");
        assert!(!clear_workspace(
            &directory,
            &workspace,
            "txn",
            &"0".repeat(64),
            None,
            &stages
        )
        .unwrap());
        assert!(workspace.join(marker_name(&nonce)).exists());
        assert!(clear_workspace(
            &directory,
            &workspace,
            "txn",
            &workspace_nonce_hash(&nonce),
            None,
            &stages
        )
        .unwrap());
        assert!(!workspace.exists());
    }

    #[test]
    fn clear_workspace_does_not_restore_scratch_in_an_unowned_workspace() {
        let (_root, workspace) = workspace_directory();
        let scratch = workspace.join(".aw-conflict-reclaim-1-2-.aw-staging-txn-1-0");
        std::fs::write(&scratch, b"foreign").expect("scratch");
        let directory = std::fs::File::open(&workspace).expect("workspace");
        assert!(!clear_workspace(
            &directory,
            &workspace,
            "txn",
            &"2".repeat(64),
            None,
            &std::collections::BTreeSet::new()
        )
        .unwrap());
        assert!(
            scratch.exists(),
            "an unowned workspace must keep every name"
        );
        assert!(!workspace.join(".aw-staging-txn-1-0").exists());
    }

    #[test]
    fn clear_workspace_leaves_a_workspace_without_a_marker() {
        let (_root, workspace) = workspace_directory();
        std::fs::write(workspace.join(format!("{STAGING_PREFIX}txn-1-0")), b"stage")
            .expect("stage");
        let directory = std::fs::File::open(&workspace).expect("workspace");
        assert!(!clear_workspace(
            &directory,
            &workspace,
            "txn",
            &"1".repeat(64),
            None,
            &std::collections::BTreeSet::new()
        )
        .unwrap());
        assert!(workspace.exists(), "an unowned workspace must stay");
        assert_eq!(std::fs::read_dir(&workspace).unwrap().count(), 1);
    }

    #[test]
    fn clear_workspace_rejects_a_non_regular_marker_before_restoring() {
        use std::os::unix::fs::MetadataExt;

        let (_root, workspace) = workspace_directory();
        let nonce = vec![9u8; WORKSPACE_NONCE_BYTES];
        std::fs::create_dir(workspace.join(marker_name(&nonce))).expect("marker directory");
        let staged = workspace.join(format!("{STAGING_PREFIX}txn-1-0"));
        std::fs::write(&staged, b"stage").expect("stage");
        let metadata = std::fs::metadata(&staged).expect("stage metadata");
        let scratch = workspace.join(format!(
            ".aw-conflict-reclaim-{}-{}-{STAGING_PREFIX}txn-1-0",
            metadata.dev(),
            metadata.ino()
        ));
        std::fs::rename(&staged, &scratch).expect("interrupted move-aside");
        let directory = std::fs::File::open(&workspace).expect("workspace");
        assert!(!clear_workspace(
            &directory,
            &workspace,
            "txn",
            &workspace_nonce_hash(&nonce),
            None,
            &std::collections::BTreeSet::new()
        )
        .unwrap());
        assert!(
            scratch.exists(),
            "no name may move before the marker type is checked"
        );
        assert!(!staged.exists());
    }

    #[test]
    fn clear_workspace_retires_an_empty_directory_only_with_a_recorded_identity() {
        use std::os::unix::fs::MetadataExt;

        let (_root, workspace) = workspace_directory();
        let directory = std::fs::File::open(&workspace).expect("workspace");
        assert!(
            !clear_workspace(
                &directory,
                &workspace,
                "txn",
                &"3".repeat(64),
                None,
                &std::collections::BTreeSet::new()
            )
            .unwrap(),
            "an empty directory without a recorded identity is not proven ours"
        );
        assert!(workspace.exists());

        let metadata = std::fs::metadata(&workspace).expect("workspace metadata");
        assert!(clear_workspace(
            &directory,
            &workspace,
            "txn",
            &"3".repeat(64),
            Some((metadata.dev(), metadata.ino())),
            &std::collections::BTreeSet::new()
        )
        .unwrap());
        assert!(!workspace.exists());
    }
}
