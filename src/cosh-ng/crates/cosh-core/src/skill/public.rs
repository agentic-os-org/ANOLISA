use std::collections::{HashMap, HashSet};
use std::fs::File;
use std::path::{Component, Path};

use rustix::fs::{open, openat, Mode, OFlags};

use super::{loader, manager::expand_path, SkillConfig, SkillLevel};

const MAX_SKILL_FILE_BYTES: u64 = 1024 * 1024;
const MAX_SKILL_CONTEXT_BYTES: usize = 100_000;
const DIRECTORY_FLAGS: OFlags = OFlags::RDONLY
    .union(OFlags::DIRECTORY)
    .union(OFlags::NOFOLLOW)
    .union(OFlags::CLOEXEC);

pub(crate) fn load_context(names: &[String], system_paths: &[String]) -> Result<String, String> {
    let disabled = crate::state::load_disabled_checked(crate::state::SKILLS_STATE)?;
    let mut seen = HashSet::new();
    let names: Vec<_> = names
        .iter()
        .map(String::as_str)
        .filter(|name| seen.insert(*name))
        .collect();
    if let Some(name) = names.iter().find(|name| disabled.contains(**name)) {
        return Err(format!("Skill {name:?} is disabled"));
    }

    let mut resources = crate::paths::resource_dirs();
    resources.system_skills.extend(
        system_paths
            .iter()
            .filter_map(|path| expand_path(path))
            .filter(|path| path.is_absolute()),
    );
    let roots = resources
        .user_skills
        .into_iter()
        .map(|path| (path, SkillLevel::User))
        .chain(
            resources
                .system_skills
                .into_iter()
                .map(|path| (path, SkillLevel::System)),
        );
    let mut selected = HashMap::new();
    for (path, level) in roots {
        let Ok(root) = path.canonicalize() else {
            continue;
        };
        let Ok(directory) = open(&root, DIRECTORY_FLAGS, Mode::empty()).map(File::from) else {
            continue;
        };
        let candidates = loader::load_skills_from_dir_using(&root, level, |path, level, base| {
            let skill = read_skill(path, level, base, &root, &directory)?;
            seen.contains(skill.name.as_str()).then_some(skill)
        });
        for skill in candidates {
            selected.entry(skill.name.clone()).or_insert(skill);
        }
        if selected.len() == names.len() {
            break;
        }
    }

    let mut context = String::new();
    for name in names {
        let skill = selected.get(name).ok_or_else(|| {
            format!("Skill {name:?} could not be loaded from installed user or system directories")
        })?;
        let guidance = crate::tool::skill::render_skill_guidance(skill, None);
        if context.len() + 2 + guidance.len() > MAX_SKILL_CONTEXT_BYTES {
            return Err("selected Skills exceed the combined context limit".into());
        }
        context.push_str("\n\n");
        context.push_str(&guidance);
    }
    Ok(context)
}

fn read_skill(
    path: &Path,
    level: SkillLevel,
    base: &Path,
    root: &Path,
    root_dir: &File,
) -> Option<SkillConfig> {
    let target = path.canonicalize().ok()?;
    let relative = target.strip_prefix(root).ok()?;
    // Reopen below the pinned root so a renamed directory cannot redirect the read.
    let mut directory = root_dir.try_clone().ok()?;
    for component in relative.parent()?.components() {
        let Component::Normal(name) = component else {
            return None;
        };
        directory = File::from(openat(&directory, name, DIRECTORY_FLAGS, Mode::empty()).ok()?);
    }
    let file = File::from(
        openat(
            &directory,
            relative.file_name()?,
            OFlags::RDONLY | OFlags::NONBLOCK | OFlags::NOFOLLOW | OFlags::CLOEXEC,
            Mode::empty(),
        )
        .ok()?,
    );
    let metadata = file.metadata().ok()?;
    if !metadata.is_file() || metadata.len() > MAX_SKILL_FILE_BYTES {
        return None;
    }
    let bytes = crate::paths::read_bounded_file(file, MAX_SKILL_FILE_BYTES).ok()?;
    let content = std::str::from_utf8(&bytes).ok()?;
    loader::parse_skill_content(content, path, level, base)
}
