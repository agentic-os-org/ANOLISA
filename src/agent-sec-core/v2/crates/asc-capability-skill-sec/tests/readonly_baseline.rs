//! Run on an actual read-only Linux mount; chmod alone is not a reproduction.
use asc_capability_skill_sec::scanner::ScannerRegistry;
use asc_capability_skill_sec::{
    ManagedSkillDir, SkillRoot, SkillSecConfig, SkillSecError, SkillSecService,
};
use std::os::unix::fs::PermissionsExt as _;
use std::time::{Duration, Instant};

#[test]
#[ignore = "requires ANOLISA_READONLY_SKILL on a real read-only mount"]
fn readonly_legacy_activation_requires_source_writes() {
    let source = std::env::var("ANOLISA_READONLY_SKILL").unwrap();
    let state = tempfile::tempdir().unwrap();
    std::fs::set_permissions(state.path(), std::fs::Permissions::from_mode(0o700)).unwrap();
    let service = SkillSecService::new(
        SkillSecConfig {
            state_dir: state.path().to_owned(),
            managed_skill_dirs: vec![ManagedSkillDir::new(&source).unwrap()],
            default_skill_dirs: vec![],
            ownership_isolation: false,
        },
        ScannerRegistry::default(),
    )
    .unwrap();
    service.initialize().unwrap();
    let root = SkillRoot::direct(source).unwrap();
    let error = service
        .certify(
            &root,
            "fixture",
            None,
            &serde_json::json!([]),
            Instant::now() + Duration::from_secs(30),
        )
        .unwrap_err();
    eprintln!("BASELINE: {error}");
    assert!(
        matches!(error, SkillSecError::Io { ref source, .. } if source.raw_os_error() == Some(30))
    );
}
