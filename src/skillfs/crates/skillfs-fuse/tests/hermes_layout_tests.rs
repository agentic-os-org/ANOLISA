//! Integration tests for the Hermes skill layout mode.

mod common;

use std::path::Path;
use std::sync::Arc;
use std::time::Duration;

use common::{MountFixture, create_skill_dir, list_dir_names};

fn seed_hermes_workspace(dir: &Path) {
    std::fs::create_dir_all(dir.join(".hub")).unwrap();
    std::fs::write(dir.join(".hub/config.json"), r#"{"version": 1}"#).unwrap();
    std::fs::write(dir.join(".bundled_manifest"), "manifest-content").unwrap();
    std::fs::write(dir.join(".no-bundled-skills"), "").unwrap();

    let apple_notes = dir.join("apple/apple-notes");
    std::fs::create_dir_all(&apple_notes).unwrap();
    std::fs::write(
        apple_notes.join("SKILL.md"),
        "---\nname: apple-notes\ndescription: notes\n---\nApple Notes skill body.\n",
    )
    .unwrap();

    let apple_music = dir.join("apple/apple-music");
    std::fs::create_dir_all(&apple_music).unwrap();
    std::fs::write(
        apple_music.join("SKILL.md"),
        "---\nname: apple-music\ndescription: music\n---\n",
    )
    .unwrap();
}

// -----------------------------------------------------------------------
// 1. Flat mode behavior unchanged
// -----------------------------------------------------------------------

#[test]
fn flat_mode_in_place_unchanged() {
    skip_if_no_fuse!();

    let fix = MountFixture::in_place(|dir| {
        create_skill_dir(dir, "my-skill");
    });

    let md_path = fix.mountpoint().join("my-skill/SKILL.md");
    let content = std::fs::read_to_string(&md_path).expect("read SKILL.md");
    assert!(
        content.contains("my-skill"),
        "flat in-place SKILL.md should be readable"
    );
}

// -----------------------------------------------------------------------
// 2. Hermes mode management path passthrough
// -----------------------------------------------------------------------

#[test]
fn hermes_management_path_stat() {
    skip_if_no_fuse!();

    let fix = MountFixture::in_place_hermes(|dir| {
        seed_hermes_workspace(dir);
    });

    let hub = fix.mountpoint().join(".hub");
    let meta = std::fs::metadata(&hub).expect("stat .hub");
    assert!(meta.is_dir(), ".hub must be a directory");
}

#[test]
fn hermes_management_path_readdir() {
    skip_if_no_fuse!();

    let fix = MountFixture::in_place_hermes(|dir| {
        seed_hermes_workspace(dir);
    });

    let hub = fix.mountpoint().join(".hub");
    let entries = list_dir_names(&hub);
    assert!(
        entries.contains(&"config.json".to_string()),
        ".hub readdir should contain config.json, got: {:?}",
        entries
    );
}

#[test]
fn hermes_management_path_mkdir_eexist() {
    skip_if_no_fuse!();

    let fix = MountFixture::in_place_hermes(|dir| {
        seed_hermes_workspace(dir);
    });

    let hub = fix.mountpoint().join(".hub");
    assert!(hub.exists(), "stat .hub should succeed first");
    let err = std::fs::create_dir(&hub).expect_err("mkdir .hub should fail");
    assert_eq!(
        err.raw_os_error(),
        Some(libc::EEXIST),
        "mkdir existing .hub must return EEXIST, got: {}",
        err
    );
}

// -----------------------------------------------------------------------
// 3. Hermes mode manifest passthrough
// -----------------------------------------------------------------------

#[test]
fn hermes_manifest_stat_and_read() {
    skip_if_no_fuse!();

    let fix = MountFixture::in_place_hermes(|dir| {
        seed_hermes_workspace(dir);
    });

    let manifest = fix.mountpoint().join(".bundled_manifest");
    let meta = std::fs::metadata(&manifest).expect("stat .bundled_manifest");
    assert!(meta.is_file(), ".bundled_manifest must be a regular file");

    let content = std::fs::read_to_string(&manifest).expect("read .bundled_manifest");
    assert_eq!(content, "manifest-content");
}

// -----------------------------------------------------------------------
// 4. Hermes mode category dir is container
// -----------------------------------------------------------------------

#[test]
fn hermes_category_dir_readdir() {
    skip_if_no_fuse!();

    let fix = MountFixture::in_place_hermes(|dir| {
        seed_hermes_workspace(dir);
    });

    let apple = fix.mountpoint().join("apple");
    let entries = list_dir_names(&apple);
    assert!(
        entries.contains(&"apple-notes".to_string()),
        "apple/ readdir should contain apple-notes, got: {:?}",
        entries
    );
    assert!(
        entries.contains(&"apple-music".to_string()),
        "apple/ readdir should contain apple-music, got: {:?}",
        entries
    );
}

// -----------------------------------------------------------------------
// 4b. Hermes root listing hides store-hidden dot directories
// -----------------------------------------------------------------------

#[test]
fn hermes_root_listing_hides_a_hidden_skill_dir() {
    skip_if_no_fuse!();

    let fix = MountFixture::normal_hermes(|dir| {
        seed_hermes_workspace(dir);
        create_skill_dir(dir, "alpha");
        // A dot-prefixed directory carrying SKILL.md: the store loader
        // skips hidden directories, so it is never a managed Skill and the
        // flat /skills listing cannot surface it. The physical Hermes root
        // listing must not surface it either.
        create_skill_dir(dir, ".hidden-skill");
    });

    let entries = list_dir_names(&fix.mountpoint().join("skills"));
    assert!(
        !entries.contains(&".hidden-skill".to_string()),
        "a hidden skill directory must not be listed, got: {:?}",
        entries
    );
    // Reverse: ordinary top-level skills and management entries stay.
    assert!(
        entries.contains(&"alpha".to_string()),
        "ordinary top-level skill must stay listed, got: {entries:?}"
    );
    assert!(
        entries.contains(&".hub".to_string()),
        "management entries must stay listed, got: {entries:?}"
    );
}

// -----------------------------------------------------------------------
// 5. Hermes mode nested skill leaf readable
// -----------------------------------------------------------------------

#[test]
fn hermes_nested_skill_md_readable() {
    skip_if_no_fuse!();

    let fix = MountFixture::in_place_hermes(|dir| {
        seed_hermes_workspace(dir);
    });

    let md = fix.mountpoint().join("apple/apple-notes/SKILL.md");
    let content = std::fs::read_to_string(&md).expect("read nested SKILL.md");
    assert!(
        content.contains("Apple Notes skill body"),
        "nested SKILL.md should be readable with correct content"
    );
}

// -----------------------------------------------------------------------
// 5b. Hermes category listing hides store-hidden dot dirs
// -----------------------------------------------------------------------

#[test]
fn hermes_category_listing_hides_a_hidden_skill_dir() {
    skip_if_no_fuse!();

    let fix = MountFixture::normal_hermes(|dir| {
        seed_hermes_workspace(dir);
        let apple = dir.join("apple");
        // A dot-prefixed directory carrying SKILL.md: the store loader skips
        // hidden directories, so it is never a managed Skill and the flat
        // /skills listing cannot surface it. The category listing must not
        // surface it either.
        create_skill_dir(&apple, ".hidden-skill");
        // Plain dot content is not a Skill and stays listed.
        std::fs::write(apple.join(".DS_Store"), "").unwrap();
    });

    let entries = list_dir_names(&fix.mountpoint().join("skills/apple"));
    assert!(
        !entries.contains(&".hidden-skill".to_string()),
        "a hidden skill directory must not be listed, got: {entries:?}"
    );
    assert!(
        entries.contains(&"apple-notes".to_string()),
        "ordinary nested skills must stay listed, got: {entries:?}"
    );
    assert!(
        entries.contains(&".DS_Store".to_string()),
        "plain dot content must stay listed, got: {entries:?}"
    );
}

// -----------------------------------------------------------------------
// 6. Management path changes do not trigger notify
//    (path classification unit test — management paths produce HermesMeta
//     which mutate callbacks skip for observe_mutation)
// -----------------------------------------------------------------------

#[test]
fn hermes_path_classification_management() {
    use skillfs_fuse::path::{
        PathType, SkillLayout, is_hermes_management_path, parse_path_with_layout,
    };

    assert!(is_hermes_management_path(".hub"));
    assert!(is_hermes_management_path(".bundled_manifest"));
    assert!(is_hermes_management_path(".no-bundled-skills"));
    assert!(!is_hermes_management_path("apple"));

    let pt = parse_path_with_layout(Path::new("/.hub"), true, SkillLayout::Hermes);
    assert!(
        matches!(pt, PathType::HermesMeta { ref name } if name == ".hub"),
        "expected HermesMeta, got: {:?}",
        pt
    );

    let pt = parse_path_with_layout(Path::new("/.hub/config.json"), true, SkillLayout::Hermes);
    assert!(
        matches!(pt, PathType::HermesMetaChild { ref name, .. } if name == ".hub"),
        "expected HermesMetaChild, got: {:?}",
        pt
    );

    let pt = parse_path_with_layout(Path::new("/apple"), true, SkillLayout::Hermes);
    assert!(
        matches!(pt, PathType::CategoryDir { ref category } if category == "apple"),
        "expected CategoryDir, got: {:?}",
        pt
    );
}

// -----------------------------------------------------------------------
// 7. Nested skill source-relative path preserved
// -----------------------------------------------------------------------

#[test]
fn hermes_nested_skill_path_preserved() {
    use skillfs_fuse::path::{PathType, SkillLayout, parse_path_with_layout};

    let pt = parse_path_with_layout(Path::new("/apple/apple-notes"), true, SkillLayout::Hermes);
    match pt {
        PathType::NestedSkillDir {
            category,
            skill_name,
        } => {
            assert_eq!(category, "apple");
            assert_eq!(skill_name, "apple-notes");
        }
        other => panic!("expected NestedSkillDir, got: {:?}", other),
    }

    let pt = parse_path_with_layout(
        Path::new("/apple/apple-notes/SKILL.md"),
        true,
        SkillLayout::Hermes,
    );
    match pt {
        PathType::NestedSkillMd {
            category,
            skill_name,
        } => {
            assert_eq!(category, "apple");
            assert_eq!(skill_name, "apple-notes");
        }
        other => panic!("expected NestedSkillMd, got: {:?}", other),
    }

    let pt = parse_path_with_layout(
        Path::new("/apple/apple-notes/scripts/run.sh"),
        true,
        SkillLayout::Hermes,
    );
    match pt {
        PathType::NestedPassthrough {
            category,
            skill_name,
            relative_path,
        } => {
            assert_eq!(category, "apple");
            assert_eq!(skill_name, "apple-notes");
            assert_eq!(relative_path, std::path::PathBuf::from("scripts/run.sh"));
        }
        other => panic!("expected NestedPassthrough, got: {:?}", other),
    }
}

// -----------------------------------------------------------------------
// 8. Management path writes do not trigger notify
// -----------------------------------------------------------------------

#[test]
fn hermes_management_path_write_no_notify() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{InMemoryNotifyClient, NotifyController};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source = tempfile::tempdir().unwrap();
    seed_hermes_workspace(source.path());

    let mut store = SkillStore::new();
    store.load_from_directory(source.path(), &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let mountpoint = tempfile::tempdir().unwrap();

    let notify_client = Arc::new(InMemoryNotifyClient::new());
    let notify_ctrl = NotifyController::new(
        notify_client.clone(),
        source.path().to_path_buf(),
        Duration::from_millis(50),
        5000,
    );

    let config = MountConfig {
        notify_controller: Some(notify_ctrl.clone()),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };

    let _handle = mount_background_configured(
        mountpoint.path(),
        source.path(),
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));

    let mp = mountpoint.path();

    // Write to a management path — should NOT trigger notify.
    std::fs::write(mp.join(".hub/new-file.json"), r#"{"test": true}"#).unwrap();
    std::fs::write(mp.join(".bundled_manifest"), "updated-manifest").unwrap();

    // Wait and check no notify was produced.
    std::thread::sleep(Duration::from_millis(300));
    notify_ctrl.flush_for_testing();
    assert!(
        notify_client.is_empty(),
        "management path writes must not trigger notify, got {} events",
        notify_client.len()
    );
}

// -----------------------------------------------------------------------
// 10. Hermes activation current — nested skill is readable
// -----------------------------------------------------------------------

#[test]
fn hermes_activation_current() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{ActiveSkillResolver, ActiveTarget};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source = tempfile::tempdir().unwrap();
    seed_hermes_workspace(source.path());

    let mut store = SkillStore::new();
    store.load_from_directory(source.path(), &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let resolver = ActiveSkillResolver::new(source.path());
    resolver.set(
        "apple/apple-notes",
        ActiveTarget::Current {
            source_dir: source.path().join("apple/apple-notes"),
        },
    );

    let mountpoint = tempfile::tempdir().unwrap();
    let config = MountConfig {
        active_resolver: Some(Arc::new(resolver)),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };

    let _handle = mount_background_configured(
        mountpoint.path(),
        source.path(),
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));

    let md = mountpoint.path().join("apple/apple-notes/SKILL.md");
    let content = std::fs::read_to_string(&md).expect("read nested SKILL.md");
    assert!(
        content.contains("Apple Notes skill body"),
        "current activation must serve live source: {content}"
    );
}

// -----------------------------------------------------------------------
// 11. Hermes activation fallback — reads from snapshot
// -----------------------------------------------------------------------

#[test]
fn hermes_activation_fallback() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{ActiveSkillResolver, ActiveTarget};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source = tempfile::tempdir().unwrap();
    seed_hermes_workspace(source.path());

    let snap_dir = source
        .path()
        .join("apple/apple-notes/.skill-meta/versions/v000001.snapshot");
    std::fs::create_dir_all(&snap_dir).unwrap();
    std::fs::write(
        snap_dir.join("SKILL.md"),
        "---\nname: apple-notes\ndescription: snapshot\n---\nSnapshot body.\n",
    )
    .unwrap();

    let mut store = SkillStore::new();
    store.load_from_directory(source.path(), &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let resolver = ActiveSkillResolver::new(source.path());
    resolver.set(
        "apple/apple-notes",
        ActiveTarget::Snapshot {
            snapshot_dir: snap_dir.clone(),
            version: "v000001.snapshot".to_string(),
        },
    );

    let mountpoint = tempfile::tempdir().unwrap();
    let config = MountConfig {
        active_resolver: Some(Arc::new(resolver)),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };

    let _handle = mount_background_configured(
        mountpoint.path(),
        source.path(),
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));

    let md = mountpoint.path().join("apple/apple-notes/SKILL.md");
    let content = std::fs::read_to_string(&md).expect("read nested SKILL.md");
    assert!(
        content.contains("Snapshot body"),
        "fallback activation must serve snapshot: {content}"
    );
}

// -----------------------------------------------------------------------
// 12. Hermes activation hidden — ENOENT on leaf, category stays visible
// -----------------------------------------------------------------------

#[test]
fn hermes_activation_hidden() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{ActiveSkillResolver, ActiveTarget};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source = tempfile::tempdir().unwrap();
    seed_hermes_workspace(source.path());

    let mut store = SkillStore::new();
    store.load_from_directory(source.path(), &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let resolver = ActiveSkillResolver::new(source.path());
    resolver.set(
        "apple/apple-notes",
        ActiveTarget::Hidden {
            reason: "test hidden".to_string(),
        },
    );
    resolver.set(
        "apple/apple-music",
        ActiveTarget::Current {
            source_dir: source.path().join("apple/apple-music"),
        },
    );

    let mountpoint = tempfile::tempdir().unwrap();
    let config = MountConfig {
        active_resolver: Some(Arc::new(resolver)),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };

    let _handle = mount_background_configured(
        mountpoint.path(),
        source.path(),
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));

    let mp = mountpoint.path();

    // Category dir itself must still be accessible.
    let apple = mp.join("apple");
    assert!(
        apple.is_dir(),
        "category dir must remain visible even with hidden children"
    );

    // Hidden leaf must return ENOENT.
    let notes = mp.join("apple/apple-notes");
    let err = std::fs::metadata(&notes).expect_err("hidden skill must return ENOENT");
    assert_eq!(
        err.raw_os_error(),
        Some(libc::ENOENT),
        "hidden nested skill lookup must return ENOENT, got: {err}"
    );

    // Category listing must omit hidden children.
    let entries = list_dir_names(&apple);
    assert!(
        !entries.contains(&"apple-notes".to_string()),
        "hidden skill must be omitted from category listing, got: {:?}",
        entries
    );

    // Visible child must still appear.
    assert!(
        entries.contains(&"apple-music".to_string()),
        "visible skill must appear in category listing, got: {:?}",
        entries
    );
}

// -----------------------------------------------------------------------
// 13. Hermes nested SKILL.md write triggers notify
// -----------------------------------------------------------------------

#[test]
fn hermes_nested_write_triggers_notify() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{InMemoryNotifyClient, NotifyController};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source = tempfile::tempdir().unwrap();
    seed_hermes_workspace(source.path());

    let mut store = SkillStore::new();
    store.load_from_directory(source.path(), &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let mountpoint = tempfile::tempdir().unwrap();

    let notify_client = Arc::new(InMemoryNotifyClient::new());
    let notify_ctrl = NotifyController::new(
        notify_client.clone(),
        source.path().to_path_buf(),
        Duration::from_millis(50),
        5000,
    );

    let config = MountConfig {
        notify_controller: Some(notify_ctrl.clone()),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };

    let _handle = mount_background_configured(
        mountpoint.path(),
        source.path(),
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));

    let mp = mountpoint.path();

    // Write to a nested SKILL.md.
    std::fs::write(
        mp.join("apple/apple-notes/SKILL.md"),
        "---\nname: apple-notes\ndescription: updated\n---\nUpdated.\n",
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));
    notify_ctrl.flush_for_testing();

    let events = notify_client.events();
    assert!(
        !events.is_empty(),
        "nested SKILL.md write must trigger notify"
    );

    let event = &events[0];
    assert_eq!(
        event.skill_id, "apple/apple-notes",
        "skillId must be category/skill"
    );
    assert!(
        event.canonical_skill_dir.ends_with("/apple/apple-notes"),
        "canonicalSkillDir must end with /apple/apple-notes, got: {}",
        event.canonical_skill_dir
    );
    assert!(
        event.paths.contains(&"SKILL.md".to_string()),
        "paths must contain SKILL.md, got: {:?}",
        event.paths
    );
}

// -----------------------------------------------------------------------
// H3-15. Hermes nested file rename triggers notify
// -----------------------------------------------------------------------

#[test]
fn hermes_nested_file_rename_triggers_notify() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{InMemoryNotifyClient, NotifyController};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source = tempfile::tempdir().unwrap();
    seed_hermes_workspace(source.path());
    std::fs::write(source.path().join("apple/apple-notes/old.txt"), "rename-me").unwrap();

    let mut store = SkillStore::new();
    store.load_from_directory(source.path(), &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let mountpoint = tempfile::tempdir().unwrap();

    let notify_client = Arc::new(InMemoryNotifyClient::new());
    let notify_ctrl = NotifyController::new(
        notify_client.clone(),
        source.path().to_path_buf(),
        Duration::from_millis(50),
        5000,
    );

    let config = MountConfig {
        notify_controller: Some(notify_ctrl.clone()),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };

    let _handle = mount_background_configured(
        mountpoint.path(),
        source.path(),
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));

    let mp = mountpoint.path();

    std::fs::rename(
        mp.join("apple/apple-notes/old.txt"),
        mp.join("apple/apple-notes/new.txt"),
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));
    notify_ctrl.flush_for_testing();

    let events = notify_client.events();
    let rename_events: Vec<_> = events
        .iter()
        .filter(|e| e.skill_id == "apple/apple-notes" && e.event_kind == "rename")
        .collect();
    assert_eq!(
        rename_events.len(),
        1,
        "nested file rename must trigger one notify for apple/apple-notes: {events:?}"
    );
    assert_eq!(rename_events[0].schema_version, 2);
    assert_eq!(rename_events[0].paths, vec!["new.txt", "old.txt"]);
}

// -----------------------------------------------------------------------
// H3-16. Hermes category rename refreshes every moved nested skill
// -----------------------------------------------------------------------

#[test]
fn hermes_category_rename_refreshes_each_moved_skill() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{InMemoryNotifyClient, NotifyController};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source = tempfile::tempdir().unwrap();
    seed_hermes_workspace(source.path());

    let mut store = SkillStore::new();
    store.load_from_directory(source.path(), &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let mountpoint = tempfile::tempdir().unwrap();

    let notify_client = Arc::new(InMemoryNotifyClient::new());
    let notify_ctrl = NotifyController::new(
        notify_client.clone(),
        source.path().to_path_buf(),
        Duration::from_millis(50),
        5000,
    );

    let config = MountConfig {
        notify_controller: Some(notify_ctrl.clone()),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };

    let _handle = mount_background_configured(
        mountpoint.path(),
        source.path(),
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));

    let mp = mountpoint.path();

    // A category rename moves the source directory of every nested skill
    // inside it, so each moved skill needs the same old/new refresh pair a
    // direct skill rename emits. Without it a resolver keeps only the old
    // ids and the moved skills read as hidden until an unrelated reconcile.
    std::fs::rename(mp.join("apple"), mp.join("banana")).unwrap();

    std::thread::sleep(Duration::from_millis(300));
    notify_ctrl.flush_for_testing();

    let events = notify_client.events();
    let mut ids: Vec<String> = events
        .iter()
        .filter(|e| e.event_kind == "rename")
        .map(|e| e.skill_id.clone())
        .collect();
    ids.sort();
    assert_eq!(
        ids,
        vec![
            "apple/apple-music".to_string(),
            "apple/apple-notes".to_string(),
            "banana/apple-music".to_string(),
            "banana/apple-notes".to_string(),
        ],
        "a Hermes category rename must refresh the old and new id of every moved skill: {events:?}"
    );

    // Only the skill ids moved: the category itself is not a skill, and the
    // moved skills survive at their new paths.
    assert!(
        events
            .iter()
            .all(|e| e.skill_id != "apple" && e.skill_id != "banana")
    );
    assert!(!source.path().join("apple").exists());
    assert!(source.path().join("banana/apple-notes/SKILL.md").is_file());
}

#[test]
fn hermes_plain_category_child_rename_stays_silent() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{InMemoryNotifyClient, NotifyController};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source = tempfile::tempdir().unwrap();
    seed_hermes_workspace(source.path());
    // A plain category child without SKILL.md is passthrough, not a skill.
    std::fs::create_dir_all(source.path().join("apple/docs")).unwrap();
    std::fs::write(source.path().join("apple/docs/readme.txt"), "notes").unwrap();

    let mut store = SkillStore::new();
    store.load_from_directory(source.path(), &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let mountpoint = tempfile::tempdir().unwrap();

    let notify_client = Arc::new(InMemoryNotifyClient::new());
    let notify_ctrl = NotifyController::new(
        notify_client.clone(),
        source.path().to_path_buf(),
        Duration::from_millis(50),
        5000,
    );

    let config = MountConfig {
        notify_controller: Some(notify_ctrl.clone()),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };

    let _handle = mount_background_configured(
        mountpoint.path(),
        source.path(),
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));

    let mp = mountpoint.path();
    std::fs::rename(mp.join("apple/docs"), mp.join("apple/manuals")).unwrap();

    std::thread::sleep(Duration::from_millis(300));
    notify_ctrl.flush_for_testing();

    // The rename landed...
    assert!(source.path().join("apple/manuals/readme.txt").is_file());
    // ...and, unlike a category rename, it must not refresh the real skills
    // beside it: only genuine categories enumerate their nested skills.
    let events = notify_client.events();
    assert!(
        events
            .iter()
            .all(|event| !event.skill_id.contains("apple-notes")
                && !event.skill_id.contains("apple-music")),
        "renaming a plain category child must not refresh any real skill: {events:?}"
    );
}

// -----------------------------------------------------------------------
// H3-17. Category rename onto a management name mints no new ids
// -----------------------------------------------------------------------

#[test]
fn hermes_category_rename_onto_a_management_name_refreshes_only_old_ids() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{InMemoryNotifyClient, NotifyController};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source_dir = tempfile::tempdir().unwrap();
    let source = source_dir.path();
    for skill in ["apple-notes", "apple-music"] {
        let dir = source.join("apple").join(skill);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(
            dir.join("SKILL.md"),
            format!("---\nname: {skill}\ndescription: d\n---\n"),
        )
        .unwrap();
    }

    let mut store = SkillStore::new();
    store.load_from_directory(source, &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let mountpoint = tempfile::tempdir().unwrap();
    let notify_client = Arc::new(InMemoryNotifyClient::new());
    let notify_ctrl = NotifyController::new(
        notify_client.clone(),
        source.to_path_buf(),
        Duration::from_millis(50),
        5000,
    );
    let config = MountConfig {
        notify_controller: Some(notify_ctrl.clone()),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };
    let _handle = mount_background_configured(
        mountpoint.path(),
        source,
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();
    std::thread::sleep(Duration::from_millis(300));

    // `.hub` is a management path, not a skill container: the rename
    // succeeds physically but must not mint `<management>/<skill>` ids for
    // the daemon to scan.
    std::fs::rename(
        mountpoint.path().join("apple"),
        mountpoint.path().join(".hub"),
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));
    notify_ctrl.flush_for_testing();

    let events = notify_client.events();
    let mut ids: Vec<String> = events
        .iter()
        .filter(|e| e.event_kind == "rename")
        .map(|e| e.skill_id.clone())
        .collect();
    ids.sort();
    assert_eq!(
        ids,
        vec![
            "apple/apple-music".to_string(),
            "apple/apple-notes".to_string(),
        ],
        "a management-name target must refresh only the old ids: {events:?}"
    );
    assert!(source.join(".hub/apple-notes/SKILL.md").is_file());
}

#[test]
fn hermes_category_rename_skips_hidden_nested_leaves() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{InMemoryNotifyClient, NotifyController};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source_dir = tempfile::tempdir().unwrap();
    let source = source_dir.path();
    for skill in ["apple-notes", "apple-music"] {
        let dir = source.join("apple").join(skill);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(
            dir.join("SKILL.md"),
            format!("---\nname: {skill}\ndescription: d\n---\n"),
        )
        .unwrap();
    }
    // A dot-prefixed leaf is a managed/reserved location: the store loader
    // skips it and the category listing hides it, so it is never a managed
    // Skill and a category rename must not refresh an id for it.
    let hidden = source.join("apple/.hidden-skill");
    std::fs::create_dir_all(&hidden).unwrap();
    std::fs::write(
        hidden.join("SKILL.md"),
        "---\nname: hidden-skill\ndescription: h\n---\n",
    )
    .unwrap();

    let mut store = SkillStore::new();
    store.load_from_directory(source, &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let mountpoint = tempfile::tempdir().unwrap();
    let notify_client = Arc::new(InMemoryNotifyClient::new());
    let notify_ctrl = NotifyController::new(
        notify_client.clone(),
        source.to_path_buf(),
        Duration::from_millis(50),
        5000,
    );
    let config = MountConfig {
        notify_controller: Some(notify_ctrl.clone()),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };
    let _handle = mount_background_configured(
        mountpoint.path(),
        source,
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();
    std::thread::sleep(Duration::from_millis(300));

    std::fs::rename(
        mountpoint.path().join("apple"),
        mountpoint.path().join("banana"),
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));
    notify_ctrl.flush_for_testing();

    let events = notify_client.events();
    let mut ids: Vec<String> = events
        .iter()
        .filter(|e| e.event_kind == "rename")
        .map(|e| e.skill_id.clone())
        .collect();
    ids.sort();
    assert_eq!(
        ids,
        vec![
            "apple/apple-music".to_string(),
            "apple/apple-notes".to_string(),
            "banana/apple-music".to_string(),
            "banana/apple-notes".to_string(),
        ],
        "hidden leaves must not produce refresh ids: {events:?}"
    );
    assert!(source.join("banana/.hidden-skill/SKILL.md").is_file());
}

#[test]
fn hermes_category_rename_to_a_hidden_name_refreshes_only_old_ids() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{InMemoryNotifyClient, NotifyController};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source_dir = tempfile::tempdir().unwrap();
    let source = source_dir.path();
    for skill in ["apple-notes", "apple-music"] {
        let dir = source.join("apple").join(skill);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(
            dir.join("SKILL.md"),
            format!("---\nname: {skill}\ndescription: d\n---\n"),
        )
        .unwrap();
    }

    let mut store = SkillStore::new();
    store.load_from_directory(source, &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let mountpoint = tempfile::tempdir().unwrap();
    let notify_client = Arc::new(InMemoryNotifyClient::new());
    let notify_ctrl = NotifyController::new(
        notify_client.clone(),
        source.to_path_buf(),
        Duration::from_millis(50),
        5000,
    );
    let config = MountConfig {
        notify_controller: Some(notify_ctrl.clone()),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };
    let _handle = mount_background_configured(
        mountpoint.path(),
        source,
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();
    std::thread::sleep(Duration::from_millis(300));

    // `.foo` is not management, but any dot-prefixed component is a
    // managed/reserved location: the rename lands physically, while only
    // the old ids are refreshed.
    std::fs::rename(
        mountpoint.path().join("apple"),
        mountpoint.path().join(".foo"),
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));
    notify_ctrl.flush_for_testing();

    let events = notify_client.events();
    let mut ids: Vec<String> = events
        .iter()
        .filter(|e| e.event_kind == "rename")
        .map(|e| e.skill_id.clone())
        .collect();
    ids.sort();
    assert_eq!(
        ids,
        vec![
            "apple/apple-music".to_string(),
            "apple/apple-notes".to_string(),
        ],
        "a hidden-name target must refresh only the old ids: {events:?}"
    );
    assert!(source.join(".foo/apple-notes/SKILL.md").is_file());
}

#[test]
fn hermes_category_rename_from_a_hidden_name_refreshes_only_new_ids() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{InMemoryNotifyClient, NotifyController};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source_dir = tempfile::tempdir().unwrap();
    let source = source_dir.path();
    // The source category is dot-prefixed: the store loader skips it, so
    // its skills were never managed under the old namespace.
    let dir = source.join(".hidden-parent").join("alpha");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(
        dir.join("SKILL.md"),
        "---\nname: alpha\ndescription: d\n---\n",
    )
    .unwrap();

    let mut store = SkillStore::new();
    store.load_from_directory(source, &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let mountpoint = tempfile::tempdir().unwrap();
    let notify_client = Arc::new(InMemoryNotifyClient::new());
    let notify_ctrl = NotifyController::new(
        notify_client.clone(),
        source.to_path_buf(),
        Duration::from_millis(50),
        5000,
    );
    let config = MountConfig {
        notify_controller: Some(notify_ctrl.clone()),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };
    let _handle = mount_background_configured(
        mountpoint.path(),
        source,
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();
    // The background mount can take a moment to establish; wait (bounded)
    // until the source category resolves through the mount so the rename
    // below cannot race the mount.
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    while std::fs::symlink_metadata(mountpoint.path().join(".hidden-parent")).is_err() {
        assert!(
            std::time::Instant::now() < deadline,
            "the mount did not expose .hidden-parent within 5s"
        );
        std::thread::sleep(Duration::from_millis(25));
    }

    std::fs::rename(
        mountpoint.path().join(".hidden-parent"),
        mountpoint.path().join("banana"),
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));
    notify_ctrl.flush_for_testing();

    // `.hidden-parent` was never a managed Skill namespace, so only the
    // new visible ids are minted; the rename must not ask the daemon to
    // refresh `<dot-name>/alpha`.
    let events = notify_client.events();
    let mut ids: Vec<String> = events
        .iter()
        .filter(|e| e.event_kind == "rename")
        .map(|e| e.skill_id.clone())
        .collect();
    ids.sort();
    assert_eq!(
        ids,
        vec!["banana/alpha".to_string()],
        "a hidden source must refresh only the new ids: {events:?}"
    );
    assert!(source.join("banana/alpha/SKILL.md").is_file());
}

#[test]
fn hermes_category_rename_between_hidden_names_stays_silent() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{InMemoryNotifyClient, NotifyController};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source_dir = tempfile::tempdir().unwrap();
    let source = source_dir.path();
    let dir = source.join(".hidden-parent").join("alpha");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(
        dir.join("SKILL.md"),
        "---\nname: alpha\ndescription: d\n---\n",
    )
    .unwrap();

    let mut store = SkillStore::new();
    store.load_from_directory(source, &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let mountpoint = tempfile::tempdir().unwrap();
    let notify_client = Arc::new(InMemoryNotifyClient::new());
    let notify_ctrl = NotifyController::new(
        notify_client.clone(),
        source.to_path_buf(),
        Duration::from_millis(50),
        5000,
    );
    let config = MountConfig {
        notify_controller: Some(notify_ctrl.clone()),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };
    let _handle = mount_background_configured(
        mountpoint.path(),
        source,
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();
    // The background mount can take a moment to establish; wait (bounded)
    // until the source category resolves through the mount so the rename
    // below cannot race the mount.
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    while std::fs::symlink_metadata(mountpoint.path().join(".hidden-parent")).is_err() {
        assert!(
            std::time::Instant::now() < deadline,
            "the mount did not expose .hidden-parent within 5s"
        );
        std::thread::sleep(Duration::from_millis(25));
    }

    std::fs::rename(
        mountpoint.path().join(".hidden-parent"),
        mountpoint.path().join(".other-hidden"),
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));
    notify_ctrl.flush_for_testing();

    // Neither namespace is managed, so there is nothing for the daemon to
    // refresh: the rename must produce no id on either side.
    let events = notify_client.events();
    let rename_ids: Vec<String> = events
        .iter()
        .filter(|e| e.event_kind == "rename")
        .map(|e| e.skill_id.clone())
        .collect();
    assert!(
        rename_ids.is_empty(),
        "a rename between two hidden categories must not notify: {events:?}"
    );
    assert!(source.join(".other-hidden/alpha/SKILL.md").is_file());
}

// -----------------------------------------------------------------------
// H3-14. Management path writes produce zero notify even with
//        staging + pending install controllers attached.
// -----------------------------------------------------------------------

#[test]
fn hermes_management_no_notify_with_install_controllers() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{
        ActiveSkillResolver, ActiveTarget, InMemoryNotifyClient, InstallerStagingController,
        NotifyController, PendingInstallController, StagingConfig, StagingMatcher, StagingPattern,
    };
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source = tempfile::tempdir().unwrap();
    seed_hermes_workspace(source.path());

    let mut store = SkillStore::new();
    store.load_from_directory(source.path(), &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let mountpoint = tempfile::tempdir().unwrap();

    let notify_client = Arc::new(InMemoryNotifyClient::new());
    let notify_ctrl = NotifyController::new(
        notify_client.clone(),
        source.path().to_path_buf(),
        Duration::from_millis(50),
        5000,
    );

    let staging_config = StagingConfig {
        patterns: vec![StagingPattern::PrefixStar(
            ".openclaw-install-stage-".to_string(),
        )],
        ..StagingConfig::default()
    };
    let matcher = Arc::new(StagingMatcher::new(staging_config));
    let staging_ctrl = InstallerStagingController::new(matcher.clone(), notify_ctrl.clone());

    let resolver = Arc::new(ActiveSkillResolver::new(source.path()));
    resolver.set(
        "apple/apple-notes",
        ActiveTarget::Current {
            source_dir: source.path().join("apple/apple-notes"),
        },
    );

    let pending_ctrl = PendingInstallController::new(
        notify_ctrl.clone(),
        Duration::from_millis(200),
        source.path().to_path_buf(),
    );

    let config = MountConfig {
        notify_controller: Some(notify_ctrl.clone()),
        staging_matcher: Some(matcher),
        staging_controller: Some(staging_ctrl),
        active_resolver: Some(resolver),
        pending_install_controller: Some(pending_ctrl.clone()),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };

    let _handle = mount_background_configured(
        mountpoint.path(),
        source.path(),
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));

    let mp = mountpoint.path();

    std::fs::write(mp.join(".hub/new-file.json"), r#"{"test": true}"#).unwrap();
    std::fs::write(mp.join(".bundled_manifest"), "updated-manifest").unwrap();

    std::thread::sleep(Duration::from_millis(300));
    pending_ctrl.flush_for_testing();
    notify_ctrl.flush_for_testing();
    assert!(
        notify_client.is_empty(),
        "management path writes must not trigger notify even with \
         staging+pending controllers, got {} events",
        notify_client.len()
    );
}

// -----------------------------------------------------------------------
// 9. Non-skill subdirectory under category is accessible
// -----------------------------------------------------------------------

#[test]
fn hermes_non_skill_subdir_accessible() {
    skip_if_no_fuse!();

    let fix = MountFixture::in_place_hermes(|dir| {
        seed_hermes_workspace(dir);
        let docs = dir.join("apple/docs");
        std::fs::create_dir_all(&docs).unwrap();
        std::fs::write(docs.join("readme.txt"), "documentation").unwrap();
        // A file living directly under the category (not in a subdir).
        std::fs::write(dir.join("apple/README.md"), "category readme").unwrap();
    });

    let docs = fix.mountpoint().join("apple/docs");
    let meta = std::fs::metadata(&docs).expect("stat apple/docs");
    assert!(meta.is_dir(), "non-skill subdir must be a directory");

    let readme = fix.mountpoint().join("apple/docs/readme.txt");
    let content = std::fs::read_to_string(&readme).expect("read readme.txt");
    assert_eq!(content, "documentation");

    // A plain file directly under the category must not be a ghost entry:
    // it must appear in the listing, stat as a file, and read back.
    let entries = list_dir_names(&fix.mountpoint().join("apple"));
    assert!(
        entries.contains(&"README.md".to_string()),
        "category direct-child file must be listed, got: {:?}",
        entries
    );
    let cat_file = fix.mountpoint().join("apple/README.md");
    let file_meta = std::fs::metadata(&cat_file).expect("stat apple/README.md");
    assert!(file_meta.is_file(), "apple/README.md must stat as a file");
    assert_eq!(
        std::fs::read_to_string(&cat_file).expect("read apple/README.md"),
        "category readme"
    );
}

// -----------------------------------------------------------------------
// 9b. Non-skill category child stays accessible even with an active
//     resolver attached (regression: non-skill children were classified
//     as nested skills and mapped to Hidden by the resolver).
// -----------------------------------------------------------------------

#[test]
fn hermes_non_skill_subdir_accessible_with_resolver() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{ActiveSkillResolver, ActiveTarget};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source = tempfile::tempdir().unwrap();
    seed_hermes_workspace(source.path());
    let docs = source.path().join("apple/docs");
    std::fs::create_dir_all(&docs).unwrap();
    std::fs::write(docs.join("readme.txt"), "documentation").unwrap();
    std::fs::write(source.path().join("apple/README.md"), "category readme").unwrap();

    let mut store = SkillStore::new();
    store.load_from_directory(source.path(), &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    // Resolver knows only the real nested skills — nothing for apple/docs.
    let resolver = ActiveSkillResolver::new(source.path());
    resolver.set(
        "apple/apple-notes",
        ActiveTarget::Current {
            source_dir: source.path().join("apple/apple-notes"),
        },
    );
    resolver.set(
        "apple/apple-music",
        ActiveTarget::Current {
            source_dir: source.path().join("apple/apple-music"),
        },
    );

    let mountpoint = tempfile::tempdir().unwrap();
    let config = MountConfig {
        active_resolver: Some(Arc::new(resolver)),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };

    let _handle = mount_background_configured(
        mountpoint.path(),
        source.path(),
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));

    let mp = mountpoint.path();

    // The non-skill directory and its file must remain accessible — they
    // are category passthrough, never subject to activation gating.
    let docs_meta =
        std::fs::metadata(mp.join("apple/docs")).expect("stat apple/docs with resolver");
    assert!(docs_meta.is_dir(), "apple/docs must remain a directory");

    let content = std::fs::read_to_string(mp.join("apple/docs/readme.txt"))
        .expect("read apple/docs/readme.txt with resolver");
    assert_eq!(content, "documentation");

    // A category direct-child file must also stay accessible with a
    // resolver attached (it must not be gated as a nested skill).
    let cat_file = mp.join("apple/README.md");
    let file_meta = std::fs::metadata(&cat_file).expect("stat apple/README.md with resolver");
    assert!(file_meta.is_file(), "apple/README.md must stat as a file");
    assert_eq!(
        std::fs::read_to_string(&cat_file).expect("read apple/README.md with resolver"),
        "category readme"
    );

    // Creating a NEW file inside a non-skill category subdir must succeed:
    // it is plain passthrough, not a hidden skill, so the write-path
    // hidden-write gate must not reject it.
    std::fs::write(mp.join("apple/docs/new.txt"), "created via mount")
        .expect("create apple/docs/new.txt with resolver");
    assert_eq!(
        std::fs::read_to_string(mp.join("apple/docs/new.txt")).expect("read back new.txt"),
        "created via mount"
    );

    // apple/ listing must still contain the non-skill children.
    let entries = list_dir_names(&mp.join("apple"));
    assert!(
        entries.contains(&"docs".to_string()),
        "non-skill child must remain listed under its category, got: {:?}",
        entries
    );
    assert!(
        entries.contains(&"README.md".to_string()),
        "category direct-child file must remain listed, got: {:?}",
        entries
    );
}

// -----------------------------------------------------------------------
// 14. Nested SKILL.md is compiled (directives stripped), not raw fd
//     passthrough, and its stat size matches the compiled payload.
// -----------------------------------------------------------------------

#[test]
fn hermes_nested_skill_md_is_compiled_not_raw() {
    skip_if_no_fuse!();

    let fix = MountFixture::in_place_hermes(|dir| {
        seed_hermes_workspace(dir);
        // Replace the nested SKILL.md with one carrying a conditional
        // directive. The compiler always strips `<!-- @if ... -->` marker
        // lines regardless of branch, so a raw passthrough read would leak
        // them while a compiled read must not.
        std::fs::write(
            dir.join("apple/apple-notes/SKILL.md"),
            "---\nname: apple-notes\ndescription: notes\n---\n\
             <!-- @if os == linux -->\nlinux-only line\n<!-- @endif -->\n\
             Apple Notes skill body.\n",
        )
        .unwrap();
    });

    let md = fix.mountpoint().join("apple/apple-notes/SKILL.md");
    let content = std::fs::read_to_string(&md).expect("read nested SKILL.md");

    assert!(
        !content.contains("<!-- @if"),
        "nested SKILL.md must be compiled (directive markers stripped), got: {content}"
    );
    assert!(
        !content.contains("@endif"),
        "compiled output must not contain directive markers, got: {content}"
    );
    assert!(
        content.contains("Apple Notes skill body"),
        "compiled body must be preserved, got: {content}"
    );

    // lookup/getattr size must match the compiled bytes served on read.
    let meta = std::fs::metadata(&md).expect("stat nested SKILL.md");
    assert_eq!(
        meta.len() as usize,
        content.len(),
        "stat size must equal compiled content length"
    );
}

// -----------------------------------------------------------------------
// 15. Nested SKILL.md served from a fallback snapshot is also compiled.
// -----------------------------------------------------------------------

#[test]
fn hermes_nested_skill_md_snapshot_is_compiled() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{ActiveSkillResolver, ActiveTarget};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source = tempfile::tempdir().unwrap();
    seed_hermes_workspace(source.path());

    let snap_dir = source
        .path()
        .join("apple/apple-notes/.skill-meta/versions/v000001.snapshot");
    std::fs::create_dir_all(&snap_dir).unwrap();
    std::fs::write(
        snap_dir.join("SKILL.md"),
        "---\nname: apple-notes\ndescription: snapshot\n---\n\
         <!-- @if os == linux -->\nsnap-linux\n<!-- @endif -->\nSnapshot body.\n",
    )
    .unwrap();

    let mut store = SkillStore::new();
    store.load_from_directory(source.path(), &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let resolver = ActiveSkillResolver::new(source.path());
    resolver.set(
        "apple/apple-notes",
        ActiveTarget::Snapshot {
            snapshot_dir: snap_dir.clone(),
            version: "v000001.snapshot".to_string(),
        },
    );

    let mountpoint = tempfile::tempdir().unwrap();
    let config = MountConfig {
        active_resolver: Some(Arc::new(resolver)),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };

    let _handle = mount_background_configured(
        mountpoint.path(),
        source.path(),
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));

    let md = mountpoint.path().join("apple/apple-notes/SKILL.md");
    let content = std::fs::read_to_string(&md).expect("read nested SKILL.md");
    assert!(
        content.contains("Snapshot body"),
        "snapshot content must be served, got: {content}"
    );
    assert!(
        !content.contains("<!-- @if"),
        "snapshot nested SKILL.md must be compiled, got: {content}"
    );
    let meta = std::fs::metadata(&md).expect("stat nested SKILL.md");
    assert_eq!(
        meta.len() as usize,
        content.len(),
        "snapshot stat size must equal compiled content length"
    );
}

// -----------------------------------------------------------------------
// 16. Nested SKILL.md write is audited and attributed to category/skill.
// -----------------------------------------------------------------------

#[test]
fn hermes_nested_write_audit_attribution() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{InMemoryEventSink, SkillEventKind, SkillEventSink};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source = tempfile::tempdir().unwrap();
    seed_hermes_workspace(source.path());

    let mut store = SkillStore::new();
    store.load_from_directory(source.path(), &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let sink = Arc::new(InMemoryEventSink::new());
    let mountpoint = tempfile::tempdir().unwrap();
    let config = MountConfig {
        event_sink: Some(sink.clone() as Arc<dyn SkillEventSink>),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };

    let _handle = mount_background_configured(
        mountpoint.path(),
        source.path(),
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));

    std::fs::write(
        mountpoint.path().join("apple/apple-notes/SKILL.md"),
        "---\nname: apple-notes\ndescription: updated\n---\nUpdated.\n",
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(150));

    let events = sink.events();
    let attributed: Vec<_> = events
        .iter()
        .filter(|e| {
            e.skill_name.as_deref() == Some("apple/apple-notes")
                && matches!(e.kind, SkillEventKind::Open | SkillEventKind::Write)
        })
        .collect();
    assert!(
        !attributed.is_empty(),
        "nested SKILL.md write must emit audit events attributed to \
         'apple/apple-notes', got: {:?}",
        events
            .iter()
            .map(|e| (e.kind, e.skill_name.clone(), e.relative_path.clone()))
            .collect::<Vec<_>>()
    );
    assert!(
        attributed
            .iter()
            .any(|e| e.relative_path.as_deref() == Some(std::path::Path::new("SKILL.md"))),
        "audit event relative_path must be SKILL.md, got: {:?}",
        attributed
            .iter()
            .map(|e| e.relative_path.clone())
            .collect::<Vec<_>>()
    );
}

// -----------------------------------------------------------------------
// 17. Nested passthrough xattr set is audited and attributed to
//     category/skill with the correct relative path.
// -----------------------------------------------------------------------

#[test]
fn hermes_nested_xattr_audit_attribution() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::security::{InMemoryEventSink, SkillEventKind, SkillEventSink};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source = tempfile::tempdir().unwrap();
    seed_hermes_workspace(source.path());
    std::fs::write(
        source.path().join("apple/apple-notes/notes.txt"),
        "note body",
    )
    .unwrap();

    let mut store = SkillStore::new();
    store.load_from_directory(source.path(), &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let sink = Arc::new(InMemoryEventSink::new());
    let mountpoint = tempfile::tempdir().unwrap();
    let config = MountConfig {
        event_sink: Some(sink.clone() as Arc<dyn SkillEventSink>),
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };

    let _handle = mount_background_configured(
        mountpoint.path(),
        source.path(),
        shared,
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));

    // Attempt to set a user.* xattr through the mount. The FUSE side emits
    // the audit event whether the underlying filesystem accepts the xattr
    // or not, so the assertion holds regardless of tmpfs xattr support.
    let target = mountpoint.path().join("apple/apple-notes/notes.txt");
    set_user_xattr(&target, "user.skillfs.test", b"1");

    std::thread::sleep(Duration::from_millis(150));

    let events = sink.events();
    let attributed: Vec<_> = events
        .iter()
        .filter(|e| {
            e.kind == SkillEventKind::Metadata
                && e.skill_name.as_deref() == Some("apple/apple-notes")
        })
        .collect();
    assert!(
        !attributed.is_empty(),
        "nested xattr set must emit a Metadata event attributed to \
         'apple/apple-notes', got: {:?}",
        events
            .iter()
            .map(|e| (e.kind, e.skill_name.clone(), e.relative_path.clone()))
            .collect::<Vec<_>>()
    );
    assert!(
        attributed
            .iter()
            .any(|e| e.relative_path.as_deref() == Some(std::path::Path::new("notes.txt"))),
        "xattr audit relative_path must be notes.txt, got: {:?}",
        attributed
            .iter()
            .map(|e| e.relative_path.clone())
            .collect::<Vec<_>>()
    );
}

// -----------------------------------------------------------------------
// 18. Mixed layout: top-level skill and nested skill coexist.
// -----------------------------------------------------------------------

#[test]
fn hermes_mixed_layout_top_level_and_nested() {
    skip_if_no_fuse!();

    let fix = MountFixture::in_place_hermes(|dir| {
        seed_hermes_workspace(dir);
        // A top-level skill living directly under the source root.
        let weather = dir.join("weather");
        std::fs::create_dir_all(&weather).unwrap();
        std::fs::write(
            weather.join("SKILL.md"),
            "---\nname: weather\ndescription: top-level\n---\n\
             <!-- @if os == linux -->\nw-linux\n<!-- @endif -->\nWeather body.\n",
        )
        .unwrap();
        std::fs::create_dir_all(weather.join("scripts")).unwrap();
        std::fs::write(weather.join("scripts/run.sh"), "#!/bin/sh\necho hi\n").unwrap();
    });

    let mp = fix.mountpoint();

    // Root listing exposes both the top-level skill and the category.
    let root_entries = list_dir_names(mp);
    assert!(
        root_entries.contains(&"weather".to_string()),
        "root must list top-level skill 'weather', got: {:?}",
        root_entries
    );
    assert!(
        root_entries.contains(&"apple".to_string()),
        "root must list category 'apple', got: {:?}",
        root_entries
    );

    // Top-level skill SKILL.md is compiled (behaves like a flat skill).
    let top_md = std::fs::read_to_string(mp.join("weather/SKILL.md"))
        .expect("read top-level skill SKILL.md");
    assert!(
        !top_md.contains("<!-- @if"),
        "top-level skill SKILL.md must be compiled, got: {top_md}"
    );
    assert!(top_md.contains("Weather body"));

    // Top-level skill passthrough file is readable.
    let script = std::fs::read_to_string(mp.join("weather/scripts/run.sh"))
        .expect("read top-level skill passthrough");
    assert_eq!(script, "#!/bin/sh\necho hi\n");

    // Nested skill still works alongside the top-level skill.
    let nested_md = std::fs::read_to_string(mp.join("apple/apple-notes/SKILL.md"))
        .expect("read nested SKILL.md");
    assert!(nested_md.contains("Apple Notes skill body"));
}

// -----------------------------------------------------------------------
// 18b. Top-level files in an in-place Hermes mount.
// -----------------------------------------------------------------------

#[test]
fn hermes_top_level_file_is_listed_and_readable() {
    skip_if_no_fuse!();

    let fix = MountFixture::in_place_hermes(|dir| {
        seed_hermes_workspace(dir);
        // A plain file at the workspace root. The in-place root readdir
        // lists the physical workspace, so this entry must be readable:
        // leaving it classified as a category made it a phantom that
        // `stat`, `cat` and `ls -l` all failed on with ENOENT.
        std::fs::write(dir.join("README.md"), "top-level readme\n").unwrap();
        std::fs::write(dir.join(".gitignore"), "*.tmp\n").unwrap();
    });

    let mp = fix.mountpoint();

    let root_entries = list_dir_names(mp);
    assert!(
        root_entries.contains(&"README.md".to_string()),
        "root must list the top-level file, got: {root_entries:?}"
    );

    let readme = std::fs::read_to_string(mp.join("README.md"))
        .expect("top-level file must be readable through the mount");
    assert_eq!(readme, "top-level readme\n");
    assert!(
        std::fs::metadata(mp.join("README.md")).unwrap().is_file(),
        "top-level file must keep its file attrs"
    );

    let ignore = std::fs::read_to_string(mp.join(".gitignore"))
        .expect("top-level dot-file must be readable through the mount");
    assert_eq!(ignore, "*.tmp\n");

    // The management file and the nested skill keep working alongside it.
    assert_eq!(
        std::fs::read_to_string(mp.join(".bundled_manifest")).unwrap(),
        "manifest-content"
    );
    let nested_md = std::fs::read_to_string(mp.join("apple/apple-notes/SKILL.md"))
        .expect("read nested SKILL.md");
    assert!(nested_md.contains("Apple Notes skill body"));
}

// -----------------------------------------------------------------------
// 18c. Reserved lifecycle names stay hidden in an in-place Hermes mount.
// -----------------------------------------------------------------------

#[test]
fn hermes_reserved_lifecycle_files_stay_hidden() {
    skip_if_no_fuse!();

    let fix = MountFixture::in_place_hermes(|dir| {
        seed_hermes_workspace(dir);
        // Plain-file shapes of the reserved lifecycle names. The S3 contract
        // keeps these names out of the ordinary view and denies mutation, so
        // the top-level file rewrite must not turn them into readable,
        // writable files.
        std::fs::write(dir.join(".certified"), "certified\n").unwrap();
        std::fs::write(dir.join(".staging"), "staging\n").unwrap();
        std::fs::write(dir.join(".quarantine"), "quarantine\n").unwrap();
        std::fs::write(dir.join(".archive"), "archive\n").unwrap();
    });

    let mp = fix.mountpoint();

    for name in [".certified", ".staging", ".quarantine", ".archive"] {
        let path = mp.join(name);
        assert!(
            std::fs::symlink_metadata(&path).is_err(),
            "{name} must stay hidden from the ordinary view"
        );
        assert!(
            std::fs::read_to_string(&path).is_err(),
            "{name} must not be readable"
        );
        assert!(
            std::fs::OpenOptions::new()
                .append(true)
                .open(&path)
                .is_err(),
            "{name} must not be openable for writing"
        );
        assert!(
            std::fs::remove_file(&path).is_err(),
            "{name} must not be removable"
        );
    }
}

// -----------------------------------------------------------------------
// 19. Conservative layout auto-detection.
// -----------------------------------------------------------------------

#[test]
fn hermes_layout_auto_detection() {
    use skillfs_fuse::{SkillLayout, detect_skill_layout};

    // Bundled manifest marker => Hermes.
    let hermes_manifest = tempfile::tempdir().unwrap();
    std::fs::write(hermes_manifest.path().join(".bundled_manifest"), "x").unwrap();
    assert_eq!(
        detect_skill_layout(hermes_manifest.path()),
        SkillLayout::Hermes,
        ".bundled_manifest must select Hermes"
    );

    // .hub directory marker => Hermes.
    let hermes_hub = tempfile::tempdir().unwrap();
    std::fs::create_dir_all(hermes_hub.path().join(".hub")).unwrap();
    assert_eq!(
        detect_skill_layout(hermes_hub.path()),
        SkillLayout::Hermes,
        ".hub/ must select Hermes"
    );

    // A bare .no-bundled-skills sentinel is NOT a strong marker => Flat.
    let flat_sentinel = tempfile::tempdir().unwrap();
    std::fs::write(flat_sentinel.path().join(".no-bundled-skills"), "").unwrap();
    create_skill_dir(flat_sentinel.path(), "my-skill");
    assert_eq!(
        detect_skill_layout(flat_sentinel.path()),
        SkillLayout::Flat,
        ".no-bundled-skills alone must NOT select Hermes"
    );

    // A plain flat workspace => Flat.
    let flat = tempfile::tempdir().unwrap();
    create_skill_dir(flat.path(), "my-skill");
    assert_eq!(
        detect_skill_layout(flat.path()),
        SkillLayout::Flat,
        "plain workspace must be Flat"
    );
}

// -----------------------------------------------------------------------
// 20. Activation enumeration matches mount discovery for mixed layouts.
// -----------------------------------------------------------------------

#[test]
fn hermes_enumerate_skill_ids_matches_mixed_layout() {
    use skillfs_fuse::security::enumerate_hermes_skill_ids;

    let dir = tempfile::tempdir().unwrap();
    seed_hermes_workspace(dir.path());
    // Top-level skill.
    std::fs::create_dir_all(dir.path().join("weather")).unwrap();
    std::fs::write(
        dir.path().join("weather/SKILL.md"),
        "---\nname: weather\n---\n",
    )
    .unwrap();
    // A subdir under the top-level skill that itself contains a SKILL.md
    // file. The mount treats this as a passthrough of the `weather` skill,
    // NOT a nested skill, so enumeration must not register `weather/scripts`.
    std::fs::create_dir_all(dir.path().join("weather/scripts")).unwrap();
    std::fs::write(dir.path().join("weather/scripts/SKILL.md"), "decoy").unwrap();
    // Non-skill category child must be excluded.
    std::fs::create_dir_all(dir.path().join("apple/docs")).unwrap();
    std::fs::write(dir.path().join("apple/docs/readme.txt"), "x").unwrap();

    let mut ids = enumerate_hermes_skill_ids(dir.path());
    ids.sort();
    assert_eq!(
        ids,
        vec![
            "apple/apple-music".to_string(),
            "apple/apple-notes".to_string(),
            "weather".to_string(),
        ],
        "enumeration must cover top-level and nested skills, excluding non-skill \
         children and top-level skill subtrees"
    );
}

/// Set a `user.*` xattr on `path` via libc (best-effort; the test only
/// needs the FUSE callback to fire so the return value is ignored).
fn set_user_xattr(path: &Path, name: &str, value: &[u8]) {
    use std::os::unix::ffi::OsStrExt;
    let c_path = std::ffi::CString::new(path.as_os_str().as_bytes()).unwrap();
    let c_name = std::ffi::CString::new(name).unwrap();
    unsafe {
        libc::lsetxattr(
            c_path.as_ptr(),
            c_name.as_ptr(),
            value.as_ptr() as *const libc::c_void,
            value.len(),
            0,
        );
    }
}

// -----------------------------------------------------------------------
// Nested skill-dir rename keeps the store in sync (same rule as the
// flat /skills rename path: drop the old leaf name, parse the new one).
// -----------------------------------------------------------------------

#[test]
fn hermes_nested_skill_dir_rename_syncs_store() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source = tempfile::tempdir().unwrap();
    seed_hermes_workspace(source.path());

    let mut store = SkillStore::new();
    store.load_from_directory(source.path(), &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let mountpoint = tempfile::tempdir().unwrap();
    let config = MountConfig {
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };
    let handle = mount_background_configured(
        mountpoint.path(),
        source.path(),
        shared.clone(),
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));
    let mp = mountpoint.path();

    std::fs::rename(
        mp.join("apple/apple-notes"),
        mp.join("apple/apple-notes-v2"),
    )
    .unwrap();

    // The physical nested skill moved.
    assert!(
        source.path().join("apple/apple-notes-v2").is_dir(),
        "physical rename must land at apple/apple-notes-v2"
    );
    assert!(
        !source.path().join("apple/apple-notes").exists(),
        "physical apple/apple-notes must be gone"
    );

    // The store dropped the dead leaf name and adopted the new one.
    assert!(
        shared.read().get("apple-notes").is_none(),
        "stale store entry for the old leaf name must be removed"
    );
    let guard = shared.read();
    let entry = guard
        .get("apple-notes-v2")
        .expect("renamed nested skill must appear in the store");
    // In in-place mode the physical source is addressed through
    // /proc/self/fd/<n>, so compare the meaningful suffix.
    assert!(
        entry.source_path.ends_with("apple/apple-notes-v2/SKILL.md"),
        "renamed entry must point at the new source path, got {}",
        entry.source_path.display()
    );
    drop(guard);

    drop(handle);
    std::thread::sleep(Duration::from_millis(150));
    let _ = std::process::Command::new("fusermount3")
        .args(["-u", &mp.to_string_lossy()])
        .output();
}

/// Regression (P1): a plain category child with no SKILL.md anywhere
/// inside is lexically classified as NestedSkillDir, but it is not a
/// skill and the store never held an entry for it — renaming it must
/// not fabricate one (no placeholder for the new name) and must not
/// disturb the unrelated real skills in the store.
#[test]
fn hermes_plain_nested_dir_rename_leaves_store_unchanged() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source = tempfile::tempdir().unwrap();
    seed_hermes_workspace(source.path());
    // A plain directory under a category: content, but no SKILL.md.
    std::fs::create_dir_all(source.path().join("apple/docs")).unwrap();
    std::fs::write(source.path().join("apple/docs/readme.txt"), "not a skill").unwrap();

    let mut store = SkillStore::new();
    store.load_from_directory(source.path(), &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    let before: Vec<String> = {
        let guard = shared.read();
        let mut names = guard
            .list()
            .iter()
            .map(|s| s.to_string())
            .collect::<Vec<_>>();
        names.sort();
        names
    };
    assert!(
        !before.contains(&"docs".to_string()),
        "plain dir must not be in the store before the rename, got {before:?}"
    );

    let mountpoint = tempfile::tempdir().unwrap();
    let config = MountConfig {
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };
    let handle = mount_background_configured(
        mountpoint.path(),
        source.path(),
        shared.clone(),
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));
    let mp = mountpoint.path();

    std::fs::rename(mp.join("apple/docs"), mp.join("apple/guides")).unwrap();

    // The physical plain directory moved.
    assert!(
        source.path().join("apple/guides/readme.txt").is_file(),
        "physical rename must land at apple/guides"
    );
    assert!(
        !source.path().join("apple/docs").exists(),
        "physical apple/docs must be gone"
    );

    // The store is untouched: no placeholder for the new name, and the
    // real skills keep their entries.
    assert!(
        shared.read().get("guides").is_none(),
        "plain dir rename must not fabricate a store entry for the new name"
    );
    assert!(
        shared.read().get("docs").is_none(),
        "plain dir rename must not create an entry for the old name"
    );
    let after: Vec<String> = {
        let guard = shared.read();
        let mut names = guard
            .list()
            .iter()
            .map(|s| s.to_string())
            .collect::<Vec<_>>();
        names.sort();
        names
    };
    assert_eq!(
        before, after,
        "plain dir rename must leave the store unchanged"
    );

    drop(handle);
    std::thread::sleep(Duration::from_millis(150));
    let _ = std::process::Command::new("fusermount3")
        .args(["-u", &mp.to_string_lossy()])
        .output();
}

/// Regression (P1): the store keys skills by bare leaf name, so a real
/// nested skill `beta/docs` may already own the key "docs" when a plain
/// `apple/docs` (no SKILL.md) is renamed. The rename must not delete
/// that unrelated entry — identity migration requires the entry to
/// originate from the renamed directory, category included.
#[test]
fn hermes_plain_nested_dir_rename_spares_same_leaf_real_skill() {
    skip_if_no_fuse!();

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, SharedSkillStore, store::SkillStore};
    use skillfs_fuse::{MountConfig, MountOptions, SkillLayout, mount_background_configured};

    let source = tempfile::tempdir().unwrap();
    seed_hermes_workspace(source.path());
    // A real same-leaf skill under ANOTHER category.
    let beta_docs = source.path().join("beta/docs");
    std::fs::create_dir_all(&beta_docs).unwrap();
    std::fs::write(
        beta_docs.join("SKILL.md"),
        "---\nname: docs\ndescription: real docs skill\n---\nbody\n",
    )
    .unwrap();
    // A plain directory under `apple` sharing the leaf name.
    std::fs::create_dir_all(source.path().join("apple/docs")).unwrap();
    std::fs::write(source.path().join("apple/docs/readme.txt"), "not a skill").unwrap();

    let mut store = SkillStore::new();
    store.load_from_directory(source.path(), &ParseConfig::default());
    let shared: SharedSkillStore = Arc::new(RwLock::new(store));

    {
        let guard = shared.read();
        let entry = guard
            .get("docs")
            .expect("the real beta/docs skill must be in the store");
        assert!(
            entry.source_path.ends_with("beta/docs/SKILL.md"),
            "store key 'docs' must be owned by beta/docs, got {}",
            entry.source_path.display()
        );
    }

    let mountpoint = tempfile::tempdir().unwrap();
    let config = MountConfig {
        skill_layout: Some(SkillLayout::Hermes),
        ..MountConfig::default()
    };
    let handle = mount_background_configured(
        mountpoint.path(),
        source.path(),
        shared.clone(),
        MountOptions::default(),
        true,
        config,
    )
    .unwrap();

    std::thread::sleep(Duration::from_millis(300));
    let mp = mountpoint.path();

    std::fs::rename(mp.join("apple/docs"), mp.join("apple/guides")).unwrap();

    // The physical plain directory moved.
    assert!(
        source.path().join("apple/guides/readme.txt").is_file(),
        "physical rename must land at apple/guides"
    );
    assert!(
        source.path().join("beta/docs/SKILL.md").is_file(),
        "the real beta/docs skill must be physically untouched"
    );

    // The other category's real skill keeps its store entry, and no
    // placeholder is fabricated for the plain directory's new name.
    {
        let guard = shared.read();
        let entry = guard
            .get("docs")
            .expect("the real beta/docs skill must survive the plain-dir rename");
        assert!(
            entry.source_path.ends_with("beta/docs/SKILL.md"),
            "the surviving 'docs' entry must still be beta/docs, got {}",
            entry.source_path.display()
        );
        assert!(
            guard.get("guides").is_none(),
            "plain dir rename must not fabricate a store entry for the new name"
        );
    }

    drop(handle);
    std::thread::sleep(Duration::from_millis(150));
    let _ = std::process::Command::new("fusermount3")
        .args(["-u", &mp.to_string_lossy()])
        .output();
}

#[test]
fn hermes_root_listing_filters_unreachable_plain_files() {
    skip_if_no_fuse!();

    let fix = MountFixture::normal_hermes(|dir| {
        seed_hermes_workspace(dir);
        std::fs::write(dir.join("README.md"), "workspace notes").unwrap();
        std::fs::write(dir.join("LICENSE"), "license").unwrap();
    });

    let root = fix.mountpoint().join("skills");
    let entries = list_dir_names(&root);
    for name in ["README.md", "LICENSE"] {
        assert_eq!(
            root.join(name).metadata().unwrap_err().kind(),
            std::io::ErrorKind::NotFound,
            "a normal Hermes mount should not resolve {name}",
        );
        assert!(
            !entries.iter().any(|entry| entry == name),
            "unreachable entry {name} was listed: {entries:?}",
        );
    }
    for name in entries {
        assert!(
            root.join(&name).exists(),
            "listed entry {name} must resolve"
        );
    }
}

#[test]
fn hermes_root_listing_preserves_reachable_entries() {
    skip_if_no_fuse!();

    let normal = MountFixture::normal_hermes(seed_hermes_workspace);
    let root = normal.mountpoint().join("skills");
    let entries = list_dir_names(&root);
    for name in ["apple", ".hub", ".bundled_manifest", "skill-discover"] {
        assert!(entries.iter().any(|entry| entry == name), "missing {name}");
    }
    assert!(root.join("apple/apple-notes/SKILL.md").is_file());
    assert!(root.join("skill-discover/SKILL.md").is_file());

    let in_place = MountFixture::in_place_hermes(|dir| {
        seed_hermes_workspace(dir);
        std::fs::write(dir.join("README.md"), "workspace notes").unwrap();
    });
    let root = in_place.mountpoint();
    assert!(list_dir_names(root).iter().any(|name| name == "README.md"));
    assert_eq!(
        std::fs::read_to_string(root.join("README.md")).unwrap(),
        "workspace notes"
    );
}

#[test]
fn root_skill_meta_is_hidden_from_listing_and_lookup() {
    skip_if_no_fuse!();

    let seed = |dir: &Path| {
        std::fs::create_dir(dir.join(".skill-meta")).unwrap();
        create_skill_dir(dir, "alpha");
    };
    for fixture in [
        MountFixture::normal(seed),
        MountFixture::in_place(seed),
        MountFixture::normal_hermes(seed),
        MountFixture::in_place_hermes(seed),
    ] {
        let root = fixture.skills_root();
        assert!(root.join("alpha/SKILL.md").is_file());
        assert!(!list_dir_names(&root).iter().any(|n| n == ".skill-meta"));
        assert_eq!(
            std::fs::metadata(root.join(".skill-meta"))
                .unwrap_err()
                .kind(),
            std::io::ErrorKind::NotFound
        );
    }
}

#[test]
fn hermes_lists_the_default_view_and_serves_virtual_discovery() {
    skip_if_no_fuse!();

    let seed = |dir: &Path| {
        seed_hermes_workspace(dir);
        create_skill_dir(dir, "top");
        create_skill_dir(dir, "other");
        std::fs::create_dir(dir.join(".skill-meta")).unwrap();
        // A physical entry must not shadow or duplicate the virtual Skill.
        create_skill_dir(&dir.join("skill-discover"), "leaf");
        std::fs::write(
            dir.join("skillfs-views.toml"),
            r#"[[view]]
name = "major"
default = true
skills = ["top"]

[[view]]
name = "secondary"
skills = ["top", "other", "apple", "apple-notes", "leaf"]
"#,
        )
        .unwrap();
    };

    for fixture in [
        MountFixture::normal_hermes(seed),
        MountFixture::in_place_hermes(seed),
    ] {
        let root = fixture.skills_root();
        let names = list_dir_names(&root);
        assert!(names.iter().any(|n| n == "top"));
        assert!(!names.iter().any(|n| n == "other"), "{names:?}");
        assert!(!names.iter().any(|n| n == ".skill-meta"), "{names:?}");
        assert!(names.iter().any(|n| n == "apple"));
        assert_eq!(list_dir_names(&root.join("apple")), ["apple-music"]);
        assert!(root.join("other/SKILL.md").is_file());
        assert!(root.join("apple/apple-notes/SKILL.md").is_file());
        assert_eq!(names.iter().filter(|n| *n == "skill-discover").count(), 1);
        assert_eq!(list_dir_names(&root.join("skill-discover")), ["SKILL.md"]);
        assert_eq!(
            std::fs::read(root.join("skill-discover/leaf/SKILL.md"))
                .unwrap_err()
                .kind(),
            std::io::ErrorKind::NotFound
        );
        let discover = root.join("skill-discover/SKILL.md");
        let manifest = std::fs::read_to_string(&discover).unwrap();
        assert!(!manifest.contains("leaf"), "{manifest}");
        assert!(manifest.contains("| other |"));
        assert!(manifest.contains("| apple-notes |"));
        assert_eq!(
            std::fs::write(discover, "replace")
                .unwrap_err()
                .raw_os_error(),
            Some(libc::EROFS)
        );
    }
}
