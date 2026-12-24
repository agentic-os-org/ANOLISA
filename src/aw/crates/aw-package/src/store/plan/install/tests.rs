//! Combined capacity uses real verified bytes so additive installs remain manageable.

use super::*;
use crate::store::tests::{snapshot, stage_tool};
use serde_json::json;
use std::{os::unix::fs::PermissionsExt, path::PathBuf, sync::atomic::AtomicBool};

mod capacity;

fn bundle(root: &Path, name: &str, bytes: &[u8]) -> PathBuf {
    let bundle = root.join(name);
    let description = stage_tool(
        &bundle,
        &format!("example.{name}"),
        "1.0.0",
        &format!("bin/{name}"),
        bytes,
    );
    fs::write(
        bundle.join("package.json"),
        serde_json::to_vec(&description).unwrap(),
    )
    .unwrap();
    bundle
}

#[test]
fn combined_prefix_byte_limit_blocks_append_without_preventing_later_removal() {
    let target = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../target/package-capacity");
    fs::create_dir_all(&target).unwrap();
    let temporary = tempfile::tempdir_in(target.canonicalize().unwrap()).unwrap();
    let root = temporary.path();
    fs::set_permissions(root, fs::Permissions::from_mode(0o700)).unwrap();
    let paths = DatabasePaths::user(Some(root), None).unwrap();
    let prefix = root.join("installed");
    let base = bundle(root, "base", b"base");
    let mant = bundle(root, "mant", b"mant");
    assert_eq!(open_bundle::inspect(&base).unwrap().payload_bytes, 4);
    assert_eq!(open_bundle::inspect(&mant).unwrap().payload_bytes, 4);
    let first = plan_with_limit(&paths, &base, &prefix, 7).unwrap();
    assert!(first.ready(), "{:?}", first.problems);
    crate::store::plan::execute(&paths, &first, &AtomicBool::new(false)).unwrap();

    let before = snapshot(root);
    let blocked = plan_with_limit(&paths, &mant, &prefix, 7).unwrap();
    assert!(!blocked.ready());
    assert!(blocked
        .problems
        .iter()
        .any(|problem| problem.code == "verification_limit"));
    assert!(crate::store::plan::execute(&paths, &blocked, &AtomicBool::new(false)).is_err());
    assert_eq!(before, snapshot(root));
    assert!(!prefix.join("bin/mant").exists());

    let exact = plan_with_limit(&paths, &mant, &prefix, 8).unwrap();
    assert!(exact.ready(), "{:?}", exact.problems);
    assert_eq!(before, snapshot(root));
    crate::store::plan::execute(&paths, &exact, &AtomicBool::new(false)).unwrap();
    let removal = crate::store::plan::uninstall(&paths, &prefix, &["example.mant".into()]).unwrap();
    assert!(removal.ready(), "{:?}", removal.problems);
    crate::store::plan::execute(&paths, &removal, &AtomicBool::new(false)).unwrap();
    assert!(prefix.join("bin/base").is_file());
    assert!(!prefix.join("bin/mant").exists());
    assert!(crate::store::plan::uninstall(&paths, &prefix, &[])
        .unwrap()
        .ready());
}
