//! Common filesystem and transaction fixtures for the package store.

use super::{
    database::*,
    digest,
    transaction::{ChangeSet, SourceFile},
    Payload,
};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    fs,
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
};

mod database;
mod management;
mod ownership;

pub(crate) fn stage_tool(
    bundle: &Path,
    id: &str,
    version: &str,
    name: &str,
    contents: &[u8],
) -> Value {
    let file = bundle.join("payload").join(name);
    fs::create_dir_all(file.parent().unwrap()).unwrap();
    fs::write(&file, contents).unwrap();
    fs::set_permissions(&file, fs::Permissions::from_mode(0o755)).unwrap();
    json!({
        "schema_version": 1, "package_id": id, "version": version,
        "os": "linux", "arch": std::env::consts::ARCH, "dependencies": [],
        "files": {name: {"sha256": digest(&file).unwrap(), "mode": 0o755}}
    })
}

pub(super) fn snapshot(root: &Path) -> BTreeMap<PathBuf, (u32, u64, Vec<u8>)> {
    snapshot_with(root, |metadata, bytes| {
        (metadata.mode(), metadata.ino(), bytes)
    })
}

fn snapshot_with<T>(root: &Path, record: fn(&fs::Metadata, Vec<u8>) -> T) -> BTreeMap<PathBuf, T> {
    let mut result = BTreeMap::new();
    for entry in fs::read_dir(root).unwrap() {
        let path = entry.unwrap().path();
        let metadata = fs::symlink_metadata(&path).unwrap();
        let bytes = if metadata.is_file() {
            fs::read(&path).unwrap()
        } else {
            Vec::new()
        };
        result.insert(path.clone(), record(&metadata, bytes));
        if metadata.is_dir() {
            result.extend(snapshot_with(&path, record));
        }
    }
    result
}

pub(super) fn tool_database(
    prefix: &Path,
    installation_id: &str,
    version: &str,
    metadata: &Payload,
) -> InstalledDatabase {
    InstalledDatabase {
        schema_version: 1,
        generation: 1,
        installations: vec![Installation {
            installation_id: installation_id.into(),
            prefix: prefix.into(),
            // SAFETY: geteuid only observes the fixture's identity.
            owner_uid: unsafe { libc::geteuid() },
            scope: Scope::User,
            manager: Manager::Raw,
            registration: Registration::Registered,
            packages: vec![InstalledPackage {
                package_id: "example.tool".into(),
                version: version.into(),
                os: "linux".into(),
                arch: std::env::consts::ARCH.into(),
                files: BTreeMap::from([("bin/tool".into(), metadata.clone())]),
                dependencies: Vec::new(),
                source: SourceEvidence {
                    bundle_sha256: None,
                    source_commit: None,
                },
                provider: None,
            }],
        }],
    }
}

pub(super) fn capacity_changes(root: &Path) -> (DatabasePaths, ChangeSet) {
    fs::set_permissions(root, fs::Permissions::from_mode(0o700)).unwrap();
    let paths = DatabasePaths::user(Some(root), None).unwrap();
    let prefix = root.join("prefix");
    let metadata = Payload {
        sha256: "a".repeat(64),
        mode: 0o755,
    };
    let installation_id = "installation".to_owned();
    let after = tool_database(&prefix, &installation_id, "1.0.0", &metadata);
    let marker = serde_json::to_vec_pretty(
        &RegistrationPointer::new(&paths, installation_id.clone()).unwrap(),
    )
    .unwrap();
    let changes = ChangeSet {
        prefix,
        installation_id,
        database_before: None,
        database_after: after,
        verify: BTreeMap::new(),
        writes: BTreeMap::from([(
            "bin/tool".into(),
            SourceFile {
                source: root.join("source"),
                metadata,
            },
        )]),
        removes: BTreeMap::new(),
        marker_before: None,
        marker_after: Some(marker),
        source_records: BTreeMap::new(),
    };
    (paths, changes)
}

pub(super) fn create_parents(prefix: &Path) {
    fs::create_dir(prefix).unwrap();
    fs::set_permissions(prefix, fs::Permissions::from_mode(0o755)).unwrap();
    for name in ["bin", ".local-packages"] {
        let directory = prefix.join(name);
        fs::create_dir(&directory).unwrap();
        fs::set_permissions(directory, fs::Permissions::from_mode(0o755)).unwrap();
    }
}
