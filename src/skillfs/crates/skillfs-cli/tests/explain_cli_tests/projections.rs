//! Package projection identity, view membership and read-only behavior.
use super::*;

fn package(root: &Path, id: &str, project: &[&str]) -> String {
    let dir = root.join(id);
    for name in ["demo", "other", "skill-discover"] {
        skill(
            &dir.join("skills"),
            name,
            &format!("---\nname: {name}\ndescription: From {id}\n---\n# {id} body\n"),
        );
    }
    fs::write(
        dir.join("plugin.json"),
        r#"{"$schema":"https://agent-plugins.org/schemas/1.0.0/plugin.schema.json","name":"example","version":"1.2"}"#,
    ).unwrap();
    format!("\n[[packages]]\nroot = {dir:?}\nid = {id:?}\nproject = {project:?}\n")
}

fn configure(root: &Path, sources: &[PathBuf], packages: &str) -> PathBuf {
    let path = config(root, sources);
    let mut text = fs::read_to_string(&path).unwrap();
    text.push_str(packages);
    fs::write(&path, text).unwrap();
    path
}

#[test]
fn offline_projection_does_not_hold_a_descriptor_per_skill() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    let path = configure(root, &[], &package(root, "big", &["demo"]));
    for i in 0..120 {
        let name = format!("s{i:03}");
        skill(
            &root.join("big/skills"),
            &name,
            &format!("---\nname: {name}\ndescription: Example\n---\n"),
        );
    }
    // Limit only this child process so parallel tests keep their own limits.
    let output = Command::new("sh")
        .env_clear()
        .env("PATH", "/usr/bin:/bin")
        .env("HOME", root)
        .current_dir(root)
        .args(["-c", r#"ulimit -n 64 && exec "$@""#, "sh"])
        .arg(env!("CARGO_BIN_EXE_skillfs"))
        .args(["explain", "--config"])
        .arg(path)
        .args(["--skill", "demo", "--format", "json"])
        .output()
        .unwrap();
    let result: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert!(output.status.success(), "{result}");
    assert_eq!(named(&result, "demo")["selected"]["package_id"], "big");
}

#[test]
fn package_blocker_reports_the_rejection_after_a_warning() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    let package = root.join("pkg");
    fs::create_dir(&package).unwrap();
    fs::write(package.join("plugin.json"), r#"{"name":"abc","mystery":1}"#).unwrap();
    let path = configure(root, &[], &format!("[[packages]]\nroot = {package:?}\n"));
    let result = report(root, &path, &[], 1);
    assert_eq!(result["phase"], "package_loading");
    let blocker = result["blocker"].as_str().unwrap();
    assert!(
        blocker.ends_with("missing or unsupported manifest schema"),
        "{blocker}"
    );
}

#[test]
fn projections_require_an_unclaimed_valid_skill_name() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    let source = root.join("source");
    let legacy = skill(&source, "demo", VALID);
    let a = package(root, "a", &["demo"]);
    let b = package(root, "b", &["demo"]);
    let conflict = |sources: &[PathBuf], packages: &str, names: &[&str]| {
        let path = configure(root, sources, packages);
        let r = report(root, &path, &[], 1);
        assert_eq!(r["phase"], "package_loading");
        let reason = r["blocker"].as_str().unwrap();
        for name in names {
            assert!(reason.contains(name), "{reason}");
        }
        assert!(!root.join("new-mount").exists());
    };
    conflict(&[source], &a, &["demo", "'a'", legacy.to_str().unwrap()]);
    conflict(&[], &(a.clone() + &b), &["demo", "'a'", "'b'"]);
    conflict(
        &[],
        &a.replace("demo", "skill-discover"),
        &["skill-discover", "virtual"],
    );
    conflict(&[], &a.replace("demo", "missing"), &["missing", "'a'"]);
    let path = configure(root, &[], &(a + &package(root, "b", &[])));
    let r = report(root, &path, &[], 0);
    assert_eq!(r["skills"].as_array().unwrap().len(), 1);
    assert_eq!(named(&r, "demo")["selected"]["package_id"], "a");
}

#[test]
fn managed_projection_reports_its_origin_with_zero_or_one_legacy_source() {
    if !live_fuse_available() {
        return;
    }
    for count in [1, 0] {
        let temp = tempfile::tempdir_in("/tmp").unwrap();
        let root = temp.path();
        let sources = [root.join("legacy")];
        skill(&sources[0], "ordinary", VALID);
        let path = configure(
            root,
            &sources[..count],
            &package(root, "reports", &["demo"]),
        );
        let mount = root.join("new-mount");
        let _stop = StopMount(root, &mount);
        start_mount(root, &path);
        let live = runtime_report(root, "demo", 0);
        assert_eq!(live["status"], "available");
        assert_eq!(live["selected"]["package_id"], "reports");
        assert_eq!(live["selected"]["version"], "1.2");
        assert_eq!(live["effective_default"], true);
    }
}

#[test]
fn secondary_projection_keeps_its_origin_and_mounted_discovery_path() {
    let temp = tempfile::tempdir_in("/tmp").unwrap();
    let root = temp.path();
    let sources = [root.join("legacy"), root.join("extra")];
    for source in &sources {
        skill(source, "ordinary", VALID);
    }
    fs::write(
        sources[0].join("skillfs-views.toml"),
        "[[view]]\nname='extra'\nskills=['demo']\n",
    )
    .unwrap();
    let path = configure(root, &sources, &package(root, "reports", &["demo"]));
    let r = report(root, &path, &[], 0);
    let demo = named(&r, "demo");
    assert_eq!(demo["selected"]["package_id"], "reports");
    assert_eq!(demo["selected"]["source"], json!(root.join("reports")));
    assert_eq!(demo["selected"]["version"], "1.2");
    assert_eq!(demo["secondary_views"], json!(["extra"]));
    assert_eq!(demo["effective_default"], false);
    assert!(
        named(&r, "ordinary")["selected"]
            .get("package_id")
            .is_none()
    );
    if !live_fuse_available() {
        return;
    }
    let mount = root.join("new-mount");
    let _stop = StopMount(root, &mount);
    start_mount(root, &path);
    let live = runtime_report(root, "demo", 0);
    for key in ["package_id", "version", "source", "path"] {
        assert_eq!(live["selected"][key], demo["selected"][key]);
    }
    assert_eq!(live["effective_default"], false);
    let discover = fs::read_to_string(mount.join("skills/skill-discover/SKILL.md")).unwrap();
    assert!(discover.contains("From reports"));
    assert!(discover.contains(mount.join("skills/demo/SKILL.md").to_str().unwrap()));
    assert!(!discover.contains(root.join("reports/skills").to_str().unwrap()));
}

#[test]
fn replacing_a_skill_directory_hides_both_views_until_remount() {
    use std::io::Read;

    if !live_fuse_available() {
        return;
    }
    let temp = tempfile::tempdir_in("/tmp").unwrap();
    let root = temp.path();
    fs::create_dir(root.join("physical")).unwrap();
    symlink(root.join("physical"), root.join("first")).unwrap();
    let first = package(root, "first", &["demo"]);
    let source = root.join("first/skills");
    let other = source.join("other/SKILL.md");
    fs::rename(&other, source.join("demo/shared.md")).unwrap();
    symlink("../demo/shared.md", &other).unwrap();
    let config = configure(root, &[], &(first + &package(root, "second", &[])));
    let mount = root.join("new-mount");
    let _stop = StopMount(root, &mount);
    start_mount(root, &config);

    let flat = mount.join("skills");
    let pkg = mount.join("plugins/first/skills");
    let discover = flat.join("skill-discover/SKILL.md");
    let mut opened = fs::File::open(flat.join("demo/SKILL.md")).unwrap();
    assert!(
        fs::read_to_string(&discover)
            .unwrap()
            .contains("From first")
    );
    // The other Skill no longer depends on the original document target.
    fs::remove_file(&other).unwrap();
    fs::write(&other, "Updated companion").unwrap();
    // Delete the original so the filesystem could reuse its inode.
    fs::remove_dir_all(source.join("demo")).unwrap();
    skill(
        &source,
        "demo",
        "---\nname: demo\ndescription: Replacement\n---\nNew\n",
    );

    for dir in [&pkg, &flat] {
        assert_eq!(
            fs::read(dir.join("demo/SKILL.md")).unwrap_err().kind(),
            std::io::ErrorKind::NotFound
        );
        assert!(
            !fs::read_dir(dir)
                .unwrap()
                .any(|e| e.unwrap().file_name() == "demo")
        );
    }
    assert!(
        !fs::read_to_string(&discover)
            .unwrap()
            .contains("From first")
    );
    let mut original = String::new();
    opened.read_to_string(&mut original).unwrap();
    assert!(original.contains("first body"));
    assert!(
        fs::read_to_string(mount.join("plugins/second/skills/demo/SKILL.md"))
            .unwrap()
            .contains("second body")
    );
    assert!(
        fs::read_to_string(pkg.join("other/SKILL.md"))
            .unwrap()
            .contains("Updated companion")
    );
}

#[test]
fn open_package_documents_survive_an_escaping_replacement() -> std::io::Result<()> {
    use std::io::{ErrorKind::NotFound, read_to_string};

    if !live_fuse_available() {
        return Ok(());
    }
    let temp = tempfile::tempdir_in("/tmp")?;
    let root = temp.path();
    let config = configure(root, &[], &package(root, "reports", &["demo"]));
    let mount = root.join("new-mount");
    let _stop = StopMount(root, &mount);
    start_mount(root, &config);

    let source = root.join("reports/skills/demo/SKILL.md");
    let original = fs::read_to_string(&source)?;
    let outside = root.join("outside");
    fs::write(&outside, "outside")?;
    for dir in ["plugins/reports/skills/demo", "skills/demo"] {
        let path = mount.join(dir).join("SKILL.md");
        let first = fs::File::open(&path)?;
        fs::write(&source, "short")?;
        let second = fs::File::open(&path)?;
        assert_eq!(fs::metadata(&path)?.len(), 5);
        fs::remove_file(&source)?;
        symlink(&outside, &source)?;

        // Readers such as cat call fstat before the first read.
        for (file, expected) in [(&first, original.as_str()), (&second, "short")] {
            assert!(file.metadata()?.len() >= expected.len() as u64);
            assert_eq!(read_to_string(file)?, expected);
        }
        assert_eq!(fs::metadata(&path).unwrap_err().kind(), NotFound);
        assert_eq!(fs::File::open(&path).unwrap_err().kind(), NotFound);
        fs::remove_file(&source)?;
        fs::write(&source, &original)?;
    }
    Ok(())
}

#[test]
fn projected_metadata_and_listing_do_not_require_readable_contents() {
    if !live_fuse_available() {
        return;
    }
    let temp = tempfile::tempdir_in("/tmp").unwrap();
    let root = temp.path();
    let config = configure(root, &[], &package(root, "reports", &["demo"]));
    let dir = root.join("reports/skills/demo");
    let private = dir.join("private");
    fs::write(&private, "secret").unwrap();
    fs::set_permissions(&private, fs::Permissions::from_mode(0o000)).unwrap();
    let mount = root.join("new-mount");
    let _stop = StopMount(root, &mount);
    start_mount(root, &config);

    let flat = mount.join("skills/demo");
    assert_eq!(fs::metadata(flat.join("private")).unwrap().len(), 6);
    if fs::File::open(&private).is_err() {
        assert_eq!(
            fs::read(flat.join("private")).unwrap_err().raw_os_error(),
            Some(libc::EACCES)
        );
    }
    fs::write(dir.join("SKILL.md"), [0xff]).unwrap();
    let names: Vec<_> = fs::read_dir(&flat)
        .unwrap()
        .map(|entry| entry.unwrap().file_name())
        .collect();
    assert!(names.iter().any(|name| name == "private"));
    assert!(names.iter().any(|name| name == "SKILL.md"));
    assert_eq!(
        fs::read(flat.join("SKILL.md")).unwrap_err().raw_os_error(),
        Some(libc::EILSEQ)
    );
}

#[test]
fn projected_slot_survives_inbox_promotions_and_host_additions_until_remount() {
    if !live_fuse_available() {
        return;
    }
    let temp = tempfile::tempdir_in("/tmp").unwrap();
    let root = temp.path();
    let source = root.join("legacy");
    skill(&source, "ordinary", VALID);
    fs::create_dir(source.join("catalog")).unwrap();
    let path = configure(
        root,
        std::slice::from_ref(&source),
        &package(root, "reports", &["demo"]),
    );
    let dir = root.join("reports/skills/demo");
    fs::create_dir(dir.join(".skill-meta")).unwrap();
    fs::write(dir.join("readme"), "resource").unwrap();
    symlink("readme", dir.join("local")).unwrap();
    symlink("../../plugin.json", dir.join("manifest")).unwrap();
    let mount = root.join("new-mount");
    let _stop = StopMount(root, &mount);
    start_mount(root, &path);
    let pkg = mount.join("plugins/reports/skills/demo");
    let flat = mount.join("skills/demo");
    let inbox = mount.join(".skillfs-inbox");
    for view in [&pkg, &flat] {
        assert!(!view.join(".skill-meta").exists());
        assert_eq!(
            fs::create_dir(view.join(".skill-meta"))
                .unwrap_err()
                .raw_os_error(),
            Some(libc::EACCES)
        );
    }
    assert_eq!(fs::read_to_string(flat.join("local")).unwrap(), "resource");
    assert!(fs::read(pkg.join("manifest")).is_ok());
    assert!(fs::read(flat.join("manifest")).is_err());
    assert!(fs::read(mount.join("skills/other/SKILL.md")).is_err());
    let original = fs::read(pkg.join("SKILL.md")).unwrap();
    assert_eq!(fs::read(flat.join("SKILL.md")).unwrap(), original);
    let readonly = |result: std::io::Result<()>| {
        assert_eq!(result.unwrap_err().raw_os_error(), Some(libc::EROFS));
    };
    readonly(fs::write(flat.join("SKILL.md"), "blocked"));
    readonly(fs::write(flat.join("new"), "blocked"));
    readonly(fs::create_dir(flat.join("subdir")));
    readonly(fs::create_dir(inbox.join("demo")));
    fs::create_dir(inbox.join("candidate")).unwrap();
    readonly(fs::rename(inbox.join("candidate"), &flat));
    readonly(fs::rename(inbox.join("candidate"), inbox.join("demo")));
    assert!(source.join("candidate").exists());
    assert!(!source.join("demo").exists());
    // The same leaf identifies a Skill in a category, but a resource
    // inside an existing Skill carries no such claim.
    readonly(fs::rename(
        inbox.join("ordinary"),
        inbox.join("catalog/demo"),
    ));
    assert!(source.join("ordinary/SKILL.md").exists());
    assert!(!source.join("catalog/demo").exists());
    fs::rename(inbox.join("candidate"), inbox.join("catalog/demo")).unwrap();
    fs::rename(inbox.join("catalog/demo"), inbox.join("ordinary/demo")).unwrap();
    assert!(source.join("ordinary/demo").is_dir());
    let added = skill(&source, "demo", VALID);
    assert!(!inbox.join("demo").exists());
    assert!(
        !fs::read_dir(&inbox)
            .unwrap()
            .any(|e| e.unwrap().file_name() == "demo")
    );
    assert_eq!(fs::read(flat.join("SKILL.md")).unwrap(), original);
    assert_eq!(fs::read_to_string(&added).unwrap(), VALID);
    let discover = fs::read_to_string(mount.join("skills/skill-discover/SKILL.md")).unwrap();
    assert!(discover.contains("From reports"));
    drop(_stop);
    assert!(
        report(root, &path, &[], 1)["blocker"]
            .as_str()
            .unwrap()
            .contains("demo")
    );
}
