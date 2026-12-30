//! Preserve cleanup diagnostics across failed direct launches.

use super::*;

#[test]
fn only_unconfirmed_cleanup_leaves_a_native_fallback_diagnostic() {
    let root = tempfile::tempdir().unwrap();
    let mut installation = Installation::open(&root.path().join("startup"), false).unwrap();
    let diagnostic = installation.path.join("service-cleanup-unconfirmed");
    let mut missing = Command::new(root.path().join("missing"));
    assert!(installation.exec(&mut missing, "missing", None).is_err());
    assert!(!diagnostic.exists());
    let warning = profile_launch::CleanupUnconfirmed("cleanup unconfirmed".into());
    let error = installation
        .exec(&mut missing, "missing", Some(&warning))
        .err()
        .unwrap();
    assert_eq!(fs::read_to_string(&diagnostic).unwrap(), warning.0);
    drop(installation);
    assert!(!diagnostic.exists());
    let error = error.to_string();
    assert!(error.contains("could not execute missing"), "{error}");
    assert!(error.contains("cleanup unconfirmed"), "{error}");
}

#[test]
fn directory_verification_failure_preserves_cleanup_warning() {
    let root = tempfile::tempdir().unwrap();
    let path = root.path().join("startup");
    let mut installation = Installation::open(&path, false).unwrap();
    fs::rename(&path, root.path().join("moved")).unwrap();
    fs::create_dir(&path).unwrap();
    let warning = profile_launch::CleanupUnconfirmed("cleanup unconfirmed".into());
    let error = installation
        .exec(&mut Command::new("missing"), "missing", Some(&warning))
        .err()
        .unwrap()
        .to_string();
    assert!(error.contains("startup directory changed"), "{error}");
    assert!(error.contains("cleanup unconfirmed"), "{error}");
}
