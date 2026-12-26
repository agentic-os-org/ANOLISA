//! Integration tests: inbox candidate manifest mutations keep the live store synchronized.

use std::path::{Path, PathBuf};
use std::time::Duration;

use skillfs_core::SharedSkillStore;

#[path = "common/mod.rs"]
mod common;

use common::MountFixture;

fn wait_for(timeout: Duration, mut predicate: impl FnMut() -> bool) -> bool {
    let deadline = std::time::Instant::now() + timeout;
    while std::time::Instant::now() < deadline {
        if predicate() {
            return true;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    predicate()
}

fn write_manifest(dir: &Path, name: &str, description: &str) {
    std::fs::create_dir_all(dir).expect("skill dir");
    let body =
        format!("---\nname: {name}\ndescription: {description}\n---\nbody of {description}\n");
    std::fs::write(dir.join("SKILL.md"), body).expect("SKILL.md");
}

fn body(store: &SharedSkillStore, key: &str) -> Option<String> {
    store.read().get(key).map(|e| e.body.clone())
}

fn inbox(m: &MountFixture, rel: &str) -> PathBuf {
    m.mountpoint().join(".skillfs-inbox").join(rel)
}

fn demo(src: &Path) {
    write_manifest(&src.join("demo"), "demo", "original");
}

#[test]
fn inbox_manifest_rename_and_truncate_refresh_the_store() {
    skip_if_no_fuse!();
    let m = MountFixture::normal(demo);
    let tmp = inbox(&m, "demo/SKILL.md.tmp");
    std::fs::write(
        &tmp,
        "---\nname: demo\ndescription: updated\n---\nbody of updated\n",
    )
    .expect("write temp manifest");
    std::fs::rename(&tmp, inbox(&m, "demo/SKILL.md")).expect("atomic rename onto manifest");
    assert!(
        wait_for(Duration::from_secs(5), || {
            body(m.store(), "demo").is_some_and(|b| b.contains("updated"))
        }),
        "atomic rename onto the inbox manifest must refresh the store, body is {:?}",
        body(m.store(), "demo")
    );
    assert!(m.source().join("demo/SKILL.md").is_file());
    let truncated = MountFixture::normal(demo);
    let frontmatter = "---\nname: demo\ndescription: original\n---\n";
    let file = std::fs::OpenOptions::new()
        .write(true)
        .open(inbox(&truncated, "demo/SKILL.md"))
        .expect("open inbox manifest");
    file.set_len(frontmatter.len() as u64)
        .expect("truncate inbox manifest");
    drop(file);
    assert!(
        wait_for(Duration::from_secs(5), || {
            body(truncated.store(), "demo").is_some_and(|b| b.is_empty())
        }),
        "truncating the inbox manifest must refresh the store, body is {:?}",
        body(truncated.store(), "demo")
    );
}

#[test]
fn in_place_inbox_manifest_rename_refreshes_under_the_canonical_spelling() {
    skip_if_no_fuse!();
    let m = MountFixture::in_place(demo);
    let canonical = m.source().join("demo/SKILL.md");
    let tmp = inbox(&m, "demo/SKILL.md.tmp");
    std::fs::write(
        &tmp,
        "---\nname: demo\ndescription: updated\n---\nbody of updated\n",
    )
    .expect("write temp manifest");
    std::fs::rename(&tmp, inbox(&m, "demo/SKILL.md")).expect("atomic rename onto manifest");
    assert!(
        wait_for(Duration::from_secs(5), || {
            body(m.store(), "demo").is_some_and(|b| b.contains("updated"))
        }),
        "in-place inbox manifest rename must refresh the store, body is {:?}",
        body(m.store(), "demo")
    );
    assert_eq!(
        m.store().read().get("demo").expect("refreshed").source_path,
        canonical,
        "the refresh must keep the canonical source-root spelling, not the fd alias"
    );
}

#[test]
fn inbox_manifest_unlink_rename_away_and_symlink_withdraw_the_store_entry() {
    skip_if_no_fuse!();
    let unlinked = MountFixture::normal(demo);
    std::fs::remove_file(inbox(&unlinked, "demo/SKILL.md")).expect("unlink inbox manifest");
    assert!(
        wait_for(Duration::from_secs(5), || body(unlinked.store(), "demo")
            .is_none()),
        "unlinking the inbox manifest must withdraw the store entry"
    );
    let renamed = MountFixture::normal(demo);
    std::fs::rename(
        inbox(&renamed, "demo/SKILL.md"),
        inbox(&renamed, "demo/SKILL.md.bak"),
    )
    .expect("rename inbox manifest away");
    assert!(
        wait_for(Duration::from_secs(5), || body(renamed.store(), "demo")
            .is_none()),
        "renaming the inbox manifest away must withdraw the store entry"
    );
    let replaced = MountFixture::normal(|src| {
        demo(src);
        write_manifest(&src.join("other"), "other", "other");
    });
    let link = replaced.source().join("demo/SKILL.md.tmp");
    std::os::unix::fs::symlink("../other/SKILL.md", &link).expect("symlink");
    std::fs::rename(
        inbox(&replaced, "demo/SKILL.md.tmp"),
        inbox(&replaced, "demo/SKILL.md"),
    )
    .expect("rename symlink onto manifest");
    assert!(
        wait_for(Duration::from_secs(5), || body(replaced.store(), "demo")
            .is_none()),
        "replacing the inbox manifest with a symlink must withdraw the stale entry"
    );
}

#[test]
fn inbox_loser_manifest_removal_keeps_the_categorized_owner() {
    skip_if_no_fuse!();
    let seed = |src: &Path| {
        write_manifest(&src.join("apple/notes"), "notes", "categorized");
        write_manifest(&src.join("notes"), "notes", "flat");
    };
    let unlinked = MountFixture::normal(seed);
    let owner = unlinked.source().join("apple/notes/SKILL.md");
    assert_eq!(
        unlinked
            .store()
            .read()
            .get("notes")
            .expect("owner")
            .source_path,
        owner
    );
    std::fs::remove_file(inbox(&unlinked, "notes/SKILL.md")).expect("unlink losing inbox manifest");
    assert_eq!(
        unlinked
            .store()
            .read()
            .get("notes")
            .expect("retained owner")
            .source_path,
        owner,
        "unlinking a losing inbox candidate must not drop the retained owner"
    );
    let renamed = MountFixture::normal(seed);
    let renamed_owner = renamed.source().join("apple/notes/SKILL.md");
    std::fs::rename(
        inbox(&renamed, "notes/SKILL.md"),
        inbox(&renamed, "notes/SKILL.md.bak"),
    )
    .expect("rename losing inbox manifest away");
    assert_eq!(
        renamed
            .store()
            .read()
            .get("notes")
            .expect("retained owner")
            .source_path,
        renamed_owner,
        "renaming a losing inbox candidate away must not drop the retained owner"
    );
}
