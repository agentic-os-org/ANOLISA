//! Directory handle lifetime for mounted and inspected packages.

use std::fs;

use super::PackageStore;
use crate::plugin::load_package;

#[test]
fn only_mounts_pin_each_registered_skill() -> Result<(), Box<dyn std::error::Error>> {
    let root = tempfile::tempdir()?;
    fs::write(
        root.path().join("plugin.json"),
        r#"{"$schema":"https://agent-plugins.org/schemas/1.0.0/plugin.schema.json","name":"demo"}"#,
    )?;
    for name in ["first", "second"] {
        let dir = root.path().join("skills").join(name);
        fs::create_dir_all(&dir)?;
        fs::write(
            dir.join("SKILL.md"),
            format!("---\nname: {name}\ndescription: Example\n---\n"),
        )?;
    }

    for (mut store, pinned) in [
        (PackageStore::new(), true),
        (PackageStore::for_inspection(), false),
    ] {
        let package = load_package(root.path(), None)
            .package
            .ok_or("invalid package")?;
        store.register(package, None)?;
        let skills = &store.get("demo").ok_or("missing package")?.skills;
        assert_eq!(skills.len(), 2);
        for skill in skills {
            assert_eq!(skill.pin.is_some(), pinned, "{}", skill.name);
        }
    }
    Ok(())
}
