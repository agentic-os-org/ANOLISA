//! Startup mappings from Cedar agent categories to existing kernel process selectors.
use std::collections::BTreeMap;
use std::io;
use std::path::Path;

use asc_policy_types::{Validate, scope::ProcessMatcher};

pub(super) fn load(path: &Path) -> io::Result<Vec<(String, ProcessMatcher)>> {
    let config = match std::fs::symlink_metadata(path) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => serde_json::json!({}),
        Err(error) => return Err(error),
        Ok(_) => {
            asc_capability_skill_sec::config::read_system_config(path).map_err(io::Error::other)?
        }
    };
    resolve(config)
}

fn resolve(config: serde_json::Value) -> io::Result<Vec<(String, ProcessMatcher)>> {
    let configured: BTreeMap<String, ProcessMatcher> =
        serde_json::from_value(config).map_err(io::Error::other)?;
    let mut matchers = Vec::new();
    // A configured entry replaces all built-in selectors for the category.
    if !configured.contains_key("cosh") {
        for name in ["cosh", "cosh-shell"] {
            matchers.push((
                "cosh".into(),
                ProcessMatcher::Name {
                    process_name: name.into(),
                },
            ));
        }
    }
    matchers.extend(configured);
    for (agent, matcher) in &matchers {
        if agent.trim().is_empty() || agent.chars().any(char::is_control) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "agentType must be a nonempty name",
            ));
        }
        matcher.validate().map_err(io::Error::other)?;
    }
    Ok(matchers)
}

#[cfg(test)]
mod tests;
