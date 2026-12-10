//! Read-only reporting of effective view membership changes.

use std::collections::{BTreeSet, HashMap, HashSet};
use std::error::Error;
use std::path::Path;

use skillfs_core::store::SkillStore;
use skillfs_core::views::ViewsConfig;

fn read_config(path: &Path) -> Result<ViewsConfig, Box<dyn Error>> {
    let content =
        std::fs::read_to_string(path).map_err(|error| format!("Cannot read {path:?}: {error}"))?;
    toml::from_str(&content).map_err(|error| format!("Cannot parse {path:?}: {error}").into())
}

fn secondary_memberships(config: &ViewsConfig) -> HashMap<&str, BTreeSet<&str>> {
    let mut memberships = HashMap::<&str, BTreeSet<&str>>::new();
    for view in config.secondary_views() {
        for skill in &view.skills {
            memberships.entry(skill).or_default().insert(&view.name);
        }
    }
    memberships
}

pub(super) fn report(
    source: &Path,
    candidate: &Path,
    store: &SkillStore,
) -> Result<(), Box<dyn Error>> {
    let current = read_config(&source.join("skillfs-views.toml"))?;
    let candidate = read_config(candidate)?;
    let current_default: HashSet<_> = current
        .effective_default_skills(store)
        .into_iter()
        .collect();
    let candidate_default: HashSet<_> = candidate
        .effective_default_skills(store)
        .into_iter()
        .collect();
    let current_secondary = secondary_memberships(&current);
    let candidate_secondary = secondary_memberships(&candidate);
    let no_views = BTreeSet::new();

    println!("Configuration preview for discovered skills");
    let mut changed = false;
    for skill in store.list() {
        match (
            current_default.contains(skill),
            candidate_default.contains(skill),
        ) {
            (false, true) => {
                println!("Default view: + {skill:?}");
                changed = true;
            }
            (true, false) => {
                println!("Default view: - {skill:?}");
                changed = true;
            }
            _ => {}
        }

        let before = current_secondary.get(skill).unwrap_or(&no_views);
        let after = candidate_secondary.get(skill).unwrap_or(&no_views);
        if before != after {
            println!("Secondary views for {skill:?}: {before:?} -> {after:?}");
            changed = true;
        }
    }
    if !changed {
        println!("No effective view membership changes.");
    }
    Ok(())
}
