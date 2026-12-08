//! Skill Security path classification helpers.
//!
//! These helpers are pure-lexical (no syscalls, no follow). They centralize
//! the "is this path one of SkillFS's protected metadata locations?" decision
//! so FUSE callbacks and policy implementations agree on the answer.

use std::path::{Component, Path, PathBuf};

/// Reserved metadata directory name under each skill.
pub const SKILL_META_DIR: &str = ".skill-meta";

/// Returns `true` when `relative_path` points at the skill-relative
/// `.skill-meta` directory itself or at any descendant of it.
///
/// `relative_path` is interpreted as the path **inside** a skill directory,
/// i.e. what `parse_path` returns as the `relative_path` of
/// `PathType::Passthrough`. It is matched lexically using path components so
/// neighbours like `.skill-meta2` and same-named subdirectories deeper in
/// the tree (e.g. `docs/.skill-meta`) do not match.
///
/// Examples:
/// * `.skill-meta` → `true`
/// * `.skill-meta/manifest.json` → `true`
/// * `.skill-meta/signatures/root.json` → `true`
/// * `.skill-meta2` → `false`
/// * `docs/.skill-meta` → `false`
/// * `` (empty) → `false`
pub fn is_skill_meta_path(relative_path: &Path) -> bool {
    let mut components = relative_path.components();
    match components.next() {
        Some(Component::Normal(name)) => name == SKILL_META_DIR,
        _ => false,
    }
}

/// Returns the `.skill-meta`-rooted suffix when **any** normal component of
/// `path` equals `SKILL_META_DIR` (`.skill-meta`), or `None` otherwise.
///
/// Used by FUSE-layer security gates where a single virtual path can span a
/// category or wrapper directory above a real skill's `.skill-meta` directory
/// (for example `/.skillfs-inbox/<category>/<skill>/.skill-meta/activation.json`
/// or a depth-shifted directory).
pub fn skill_meta_subpath(path: &Path) -> Option<PathBuf> {
    let components: Vec<_> = path.components().collect();
    let idx = components
        .iter()
        .position(|c| matches!(c, Component::Normal(name) if *name == SKILL_META_DIR))?;
    let suffix: PathBuf = components[idx..].iter().map(|c| c.as_os_str()).collect();
    Some(suffix)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    #[test]
    fn matches_exact_skill_meta() {
        assert!(is_skill_meta_path(Path::new(".skill-meta")));
    }

    #[test]
    fn matches_nested_under_skill_meta() {
        assert!(is_skill_meta_path(Path::new(".skill-meta/manifest.json")));
        assert!(is_skill_meta_path(Path::new(
            ".skill-meta/signatures/root.json"
        )));
        assert!(is_skill_meta_path(&PathBuf::from(".skill-meta/a/b/c")));
    }

    #[test]
    fn rejects_neighbour_names() {
        assert!(!is_skill_meta_path(Path::new(".skill-meta2")));
        assert!(!is_skill_meta_path(Path::new(".skill-met")));
        assert!(!is_skill_meta_path(Path::new("skill-meta")));
    }

    #[test]
    fn rejects_nested_skill_meta_below_other_dir() {
        assert!(!is_skill_meta_path(Path::new("docs/.skill-meta")));
        assert!(!is_skill_meta_path(Path::new("a/b/.skill-meta/c")));
    }

    #[test]
    fn rejects_empty_relative_path() {
        assert!(!is_skill_meta_path(Path::new("")));
    }

    #[test]
    fn skill_meta_subpath_matches_any_component_depth() {
        assert_eq!(
            skill_meta_subpath(Path::new(".skill-meta")),
            Some(PathBuf::from(".skill-meta"))
        );
        assert_eq!(
            skill_meta_subpath(Path::new(".skill-meta/activation.json")),
            Some(PathBuf::from(".skill-meta/activation.json"))
        );
        assert_eq!(
            skill_meta_subpath(Path::new("apple-notes/.skill-meta/activation.json")),
            Some(PathBuf::from(".skill-meta/activation.json"))
        );
        assert_eq!(
            skill_meta_subpath(Path::new(
                "wrapper/target/.skill-meta/versions/v1.snapshot/SKILL.md"
            )),
            Some(PathBuf::from(".skill-meta/versions/v1.snapshot/SKILL.md"))
        );
        assert_eq!(skill_meta_subpath(Path::new(".skill-meta2/x")), None);
        assert_eq!(skill_meta_subpath(Path::new("docs/readme.md")), None);
        assert_eq!(skill_meta_subpath(Path::new("")), None);
    }
}
