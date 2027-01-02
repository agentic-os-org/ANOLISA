use std::path::Path;

use sha2::{Digest, Sha256};

use super::types::{SkillConfig, SkillLevel};
use super::SKILL_MANIFEST;

/// Load a single skill directory or a collection, supporting these layouts:
/// - Single skill: `<base>/SKILL.md`
/// - Directory format (preferred): `<base>/<name>/SKILL.md`
/// - Flat format (legacy compat): `<base>/<name>.md`
///
/// A root manifest identifies a single skill; its supporting files are not
/// scanned as separate skills. Collections tolerate mixed layouts, with
/// directory-format taking precedence over a flat file with the same name.
pub fn load_skills_from_dir(base_dir: &Path, level: SkillLevel) -> Vec<SkillConfig> {
    load_skills_from_dir_using(base_dir, level, parse_skill_file)
}

pub(super) fn load_skills_from_dir_using(
    base_dir: &Path,
    level: SkillLevel,
    parse: impl Fn(&Path, SkillLevel, &Path) -> Option<SkillConfig>,
) -> Vec<SkillConfig> {
    let manifest = base_dir.join(SKILL_MANIFEST);
    if manifest.exists() {
        return parse(&manifest, level, base_dir).into_iter().collect();
    }

    let entries = match std::fs::read_dir(base_dir) {
        Ok(e) => e,
        Err(_) => return Vec::new(),
    };

    let mut skills: Vec<SkillConfig> = Vec::new();
    let mut flat_files: Vec<std::path::PathBuf> = Vec::new();

    for entry in entries.flatten() {
        let path = entry.path();
        if path.is_dir() {
            let manifest = path.join(SKILL_MANIFEST);
            if manifest.exists() {
                if let Some(skill) = parse(&manifest, level, &path) {
                    skills.push(skill);
                }
            }
        } else if path.extension().is_some_and(|ext| ext == "md") {
            // Skip a top-level SKILL.md sitting directly in the base dir
            if path.file_name().is_some_and(|n| n == SKILL_MANIFEST) {
                continue;
            }
            flat_files.push(path);
        }
    }

    for path in flat_files {
        let skill_base = path.parent().unwrap_or(base_dir).to_path_buf();
        if let Some(skill) = parse(&path, level, &skill_base) {
            if !skills.iter().any(|s| s.name == skill.name) {
                skills.push(skill);
            }
        }
    }

    skills
}

/// Parse a single skill file (SKILL.md inside a dir or a flat .md).
pub fn parse_skill_file(path: &Path, level: SkillLevel, base_dir: &Path) -> Option<SkillConfig> {
    let content = std::fs::read_to_string(path).ok()?;
    parse_skill_content(&content, path, level, base_dir)
}

/// Parse skill content (YAML frontmatter + markdown body).
pub fn parse_skill_content(
    content: &str,
    file_path: &Path,
    level: SkillLevel,
    base_dir: &Path,
) -> Option<SkillConfig> {
    let normalized = normalize_skill_file_content(content);
    let trimmed = normalized.trim_start();

    // Both the opening and closing `---` markers must be the only content
    // on their line, ignoring whitespace.
    let (open_line, after_open) = trimmed.split_once('\n')?;
    if open_line.trim_end() != "---" {
        return None;
    }

    let mut frontmatter_lines: Vec<&str> = Vec::new();
    let mut body_rest: Option<&str> = None;
    let mut consumed = 0usize;

    for raw_line in after_open.split_inclusive('\n') {
        consumed += raw_line.len();
        let line = raw_line.trim_end_matches(['\r', '\n']);
        if line.trim() == "---" {
            // Everything after this line is the body.
            body_rest = Some(&after_open[consumed..]);
            break;
        }
        frontmatter_lines.push(line);
    }

    // If no closing `---` found, invalid frontmatter
    let body_raw = body_rest?;
    let frontmatter = frontmatter_lines.join("\n");
    let body = body_raw.trim_start_matches(['\r', '\n']).to_string();

    let yaml: serde_yaml::Value = serde_yaml::from_str(&frontmatter).ok()?;

    let name = yaml
        .get("name")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string())
        .or_else(|| derive_name_from_path(file_path))?;

    let description = yaml
        .get("description")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();

    let allowed_tools = parse_allowed_tools(&yaml);

    Some(SkillConfig {
        name,
        description,
        allowed_tools,
        body,
        level,
        file_path: file_path.to_path_buf(),
        base_dir: base_dir.to_path_buf(),
        content_sha256: hex::encode(Sha256::digest(content.as_bytes())),
    })
}

fn derive_name_from_path(file_path: &Path) -> Option<String> {
    let file_name = file_path.file_name()?.to_str()?;
    if file_name == SKILL_MANIFEST {
        // Directory format: use parent dir name
        file_path
            .parent()?
            .file_name()?
            .to_str()
            .map(|s| s.to_string())
    } else {
        // Flat format: use file stem
        file_path.file_stem()?.to_str().map(|s| s.to_string())
    }
}

fn parse_allowed_tools(yaml: &serde_yaml::Value) -> Vec<String> {
    match yaml.get("allowedTools") {
        Some(serde_yaml::Value::Sequence(seq)) => seq
            .iter()
            .filter_map(|v| v.as_str().map(|s| s.trim().to_string()))
            .filter(|s| !s.is_empty())
            .collect(),
        Some(serde_yaml::Value::String(s)) => s
            .split(',')
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .collect(),
        _ => Vec::new(),
    }
}

/// Strip BOM and normalize CRLF -> LF.
fn normalize_skill_file_content(content: &str) -> String {
    let stripped = content.strip_prefix('\u{feff}').unwrap_or(content);
    stripped.replace("\r\n", "\n")
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    #[test]
    fn parse_skill_md_with_frontmatter() {
        let dir = tempfile::tempdir().unwrap();
        let skill_dir = dir.path().join("my-skill");
        std::fs::create_dir_all(&skill_dir).unwrap();
        let skill_path = skill_dir.join("SKILL.md");
        let mut f = std::fs::File::create(&skill_path).unwrap();
        writeln!(
            f,
            "---\nname: my-skill\ndescription: A test skill\nallowedTools:\n  - shell\n  - read_file\n---\n\nYou are a test skill."
        )
        .unwrap();

        let skill = parse_skill_file(&skill_path, SkillLevel::User, &skill_dir).unwrap();
        assert_eq!(skill.name, "my-skill");
        assert_eq!(skill.description, "A test skill");
        assert_eq!(skill.allowed_tools, vec!["shell", "read_file"]);
        assert!(skill.body.contains("You are a test skill"));
        assert_eq!(skill.level, SkillLevel::User);
        assert_eq!(skill.base_dir, skill_dir);
    }

    #[test]
    fn content_hash_uses_exact_bytes_before_normalization() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("SKILL.md");
        let normalized = "---\nname: demo\n---\n\nBody.\n";
        let raw = "\u{feff}---\r\nname: demo\r\n---\r\n\r\nBody.\r\n";
        let skill = parse_skill_content(raw, &path, SkillLevel::Project, dir.path()).unwrap();
        assert_eq!(
            skill.content_sha256,
            hex::encode(Sha256::digest(raw.as_bytes()))
        );
        assert_ne!(
            skill.content_sha256,
            hex::encode(Sha256::digest(normalized.as_bytes()))
        );
        assert_eq!(skill.body, "Body.\n");
    }

    #[test]
    fn parse_flat_md_backward_compat() {
        let dir = tempfile::tempdir().unwrap();
        let skill_path = dir.path().join("old-skill.md");
        let mut f = std::fs::File::create(&skill_path).unwrap();
        writeln!(
            f,
            "---\ndescription: Old format skill\n---\n\nOld skill prompt."
        )
        .unwrap();

        let skill = parse_skill_file(&skill_path, SkillLevel::User, dir.path()).unwrap();
        assert_eq!(skill.name, "old-skill");
        assert_eq!(skill.description, "Old format skill");
        assert!(skill.body.contains("Old skill prompt"));
    }

    #[test]
    fn parse_inline_allowed_tools() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("a.md");
        std::fs::write(
            &path,
            "---\nname: a\ndescription: x\nallowedTools: shell, read_file\n---\n\nbody",
        )
        .unwrap();
        let skill = parse_skill_file(&path, SkillLevel::User, dir.path()).unwrap();
        assert_eq!(skill.allowed_tools, vec!["shell", "read_file"]);
    }

    #[test]
    fn load_skills_from_dir_mixed_layouts() {
        let dir = tempfile::tempdir().unwrap();
        let skills_dir = dir.path();

        // Directory format
        let skill_a_dir = skills_dir.join("skill-a");
        std::fs::create_dir_all(&skill_a_dir).unwrap();
        std::fs::write(
            skill_a_dir.join("SKILL.md"),
            "---\nname: skill-a\ndescription: Dir format\n---\n\nSkill A body.",
        )
        .unwrap();

        // Flat format
        std::fs::write(
            skills_dir.join("skill-b.md"),
            "---\nname: skill-b\ndescription: Flat format\n---\n\nSkill B body.",
        )
        .unwrap();

        let skills = load_skills_from_dir(skills_dir, SkillLevel::User);
        assert_eq!(skills.len(), 2);
        assert!(skills.iter().any(|s| s.name == "skill-a"));
        assert!(skills.iter().any(|s| s.name == "skill-b"));
    }

    #[test]
    fn single_skill_directory_does_not_expose_supporting_skills() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(
            dir.path().join("SKILL.md"),
            "---\nname: ws-ckpt\ndescription: Checkpoints\n---\n\nUse scripts/check.sh.",
        )
        .unwrap();
        let support = "---\nname: support\ndescription: Reference only\n---\n\nDetails.";
        std::fs::write(dir.path().join("reference.md"), support).unwrap();
        let nested = dir.path().join("examples");
        std::fs::create_dir(&nested).unwrap();
        std::fs::write(nested.join("SKILL.md"), support).unwrap();

        let skills = load_skills_from_dir(dir.path(), SkillLevel::System);

        assert_eq!(skills.len(), 1);
        assert_eq!(skills[0].name, "ws-ckpt");
        assert_eq!(skills[0].level, SkillLevel::System);
        assert_eq!(skills[0].base_dir, dir.path());
        assert_eq!(skills[0].file_path, dir.path().join("SKILL.md"));
    }

    #[test]
    fn invalid_single_skill_does_not_fall_back_to_supporting_files() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(dir.path().join("SKILL.md"), "Missing frontmatter").unwrap();
        std::fs::write(
            dir.path().join("reference.md"),
            "---\nname: reference\ndescription: Reference only\n---\n\nDetails.",
        )
        .unwrap();

        assert!(load_skills_from_dir(dir.path(), SkillLevel::System).is_empty());
    }

    #[test]
    fn collection_does_not_search_nested_collections() {
        let dir = tempfile::tempdir().unwrap();
        let nested = dir.path().join("category/nested-skill");
        std::fs::create_dir_all(&nested).unwrap();
        std::fs::write(
            nested.join("SKILL.md"),
            "---\nname: nested\ndescription: Nested skill\n---\n\nDetails.",
        )
        .unwrap();

        assert!(load_skills_from_dir(dir.path(), SkillLevel::System).is_empty());
    }

    #[test]
    fn normalize_strips_bom_and_crlf() {
        let content = "\u{feff}---\r\nname: test\r\ndescription: x\r\n---\r\n\r\nBody.";
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("t.md");
        std::fs::write(&path, content).unwrap();
        let skill = parse_skill_file(&path, SkillLevel::User, dir.path()).unwrap();
        assert_eq!(skill.name, "test");
        assert!(skill.body.contains("Body."));
    }

    #[test]
    fn missing_frontmatter_returns_none() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("nofm.md");
        std::fs::write(&path, "Just a markdown body without frontmatter.").unwrap();
        assert!(parse_skill_file(&path, SkillLevel::User, dir.path()).is_none());
    }

    #[test]
    fn non_exact_opening_fence_returns_none() {
        let dir = tempfile::tempdir().unwrap();
        for (name, content) in [
            ("thematic.md", "----\n---\nBody."),
            ("attached.md", "---not-frontmatter\n---\nBody."),
            ("trailing_text.md", "--- heading\nname: x\n---\nBody."),
        ] {
            let path = dir.path().join(name);
            std::fs::write(&path, content).unwrap();
            assert!(
                parse_skill_file(&path, SkillLevel::User, dir.path()).is_none(),
                "{name} unexpectedly parsed as frontmatter"
            );
        }
    }

    #[test]
    fn opening_fence_with_trailing_spaces_parses() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("spaced.md");
        std::fs::write(&path, "---   \t\nname: spaced\ndescription: ok\n---\nBody.").unwrap();
        let skill = parse_skill_file(&path, SkillLevel::User, dir.path()).unwrap();
        assert_eq!(skill.name, "spaced");
    }

    #[test]
    fn parse_skill_content_handles_double_cr_crlf_without_body_bleed() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("SKILL.md");

        // Surviving \r\n lines after single-pass CRLF normalization must not
        // undercount consumed bytes and leak the closing fence into the body.
        let ascii_raw = "---\nname: demo\r\r\ndescription: hi\r\r\n---\r\r\nBody.\n";
        let skill = parse_skill_content(ascii_raw, &path, SkillLevel::Project, dir.path()).unwrap();
        assert_eq!(skill.name, "demo");
        assert_eq!(skill.description, "hi");
        assert_eq!(skill.body, "Body.\n");

        // Closing fence at EOF without trailing newline should yield an empty body.
        let eof_raw = "---\nname: eof\r\r\n---";
        let eof_skill =
            parse_skill_content(eof_raw, &path, SkillLevel::Project, dir.path()).unwrap();
        assert_eq!(eof_skill.name, "eof");
        assert_eq!(eof_skill.body, "");
    }

    #[test]
    fn parse_skill_content_handles_double_cr_crlf_utf8_without_panic() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("SKILL.md");

        // Undercounted byte offset previously landed inside multi-byte '中' and panicked.
        let utf8_raw =
            "---\na: 1\r\r\nb: 2\r\r\nc: 3\r\r\nd: 4\r\r\ne: 5\r\r\nf: 6\r\r\nname: 中\r\r\n---\nBody.\n";
        let utf8_skill =
            parse_skill_content(utf8_raw, &path, SkillLevel::Project, dir.path()).unwrap();
        assert_eq!(utf8_skill.name, "中");
        assert_eq!(utf8_skill.body, "Body.\n");
    }
}
