//! Persistent first-use trust for skills loaded from untrusted locations.

use std::fs;
use std::io::Write;
use std::path::Path;

use fs2::FileExt;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use super::types::{SkillConfig, SkillLevel};
use super::{metadata_render, METADATA_RENDER_MAX, PATH_RENDER_MAX};
use crate::state::states_dir;

const TRUSTED_SKILLS_STATE: &str = "skill-trusted.json";
const TRUSTED_SKILLS_LOCK: &str = "skill-trusted.lock";
const MAX_SKILL_STATE_BYTES: u64 = 1024 * 1024;
const APPROVAL_PREVIEW_MAX_BYTES: usize = 4096;

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
struct TrustedSkillState {
    #[serde(default)]
    trusted: Vec<TrustedSkill>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
struct TrustedSkill {
    name: String,
    level: String,
    source: Value,
    content_sha256: String,
}

pub(crate) fn requires_approval(skill: &SkillConfig) -> bool {
    matches!(
        skill.level,
        SkillLevel::Project | SkillLevel::Custom | SkillLevel::Extension
    ) && !is_trusted(skill)
}

pub(crate) fn trust(skill: &SkillConfig) -> Result<(), String> {
    with_trust_lock(|| {
        let mut state = load_state_checked()?;
        let pin = pin_for(skill);
        if !state.trusted.contains(&pin) {
            state.trusted.push(pin);
            save_state(&state)?;
        }
        Ok(())
    })
}

pub(crate) fn approval_input(skill: &SkillConfig, params: &Value) -> Value {
    let mut input = params.clone();
    input["_skill_approval"] = json!({
        "preview": approval_preview(skill),
    });
    input
}

fn approval_preview(skill: &SkillConfig) -> String {
    format!(
        "Skill: {}\nSource: {}\nLevel: {}\nSHA-256: {}\nContent preview: {}",
        metadata_render(&skill.name, METADATA_RENDER_MAX),
        metadata_render(&skill.file_path.display().to_string(), PATH_RENDER_MAX),
        skill.level,
        skill.content_sha256,
        metadata_render(&skill.body, APPROVAL_PREVIEW_MAX_BYTES),
    )
}

fn is_trusted(skill: &SkillConfig) -> bool {
    load_state().trusted.contains(&pin_for(skill))
}

fn pin_for(skill: &SkillConfig) -> TrustedSkill {
    TrustedSkill {
        name: skill.name.clone(),
        level: skill.level.to_string(),
        source: path_identity(&skill.file_path),
        content_sha256: skill.content_sha256.clone(),
    }
}

fn path_identity(path: &Path) -> Value {
    let resolved = path.canonicalize().unwrap_or_else(|_| path.to_path_buf());
    match resolved.to_str() {
        Some(path) => json!(path),
        None => json!(resolved.as_os_str().as_encoded_bytes()),
    }
}

fn load_state() -> TrustedSkillState {
    match load_state_checked() {
        Ok(state) => state,
        Err(error) => {
            tracing::warn!(error = ?error, "skill trust store unreadable; treating all skills as untrusted");
            TrustedSkillState::default()
        }
    }
}

fn load_state_checked() -> Result<TrustedSkillState, String> {
    let Some(dir) = states_dir() else {
        return Ok(TrustedSkillState::default());
    };
    let path = dir.join(TRUSTED_SKILLS_STATE);
    let Some(file) =
        crate::paths::open_optional_regular_file(&path).map_err(|error| error.to_string())?
    else {
        return Ok(TrustedSkillState::default());
    };
    let bytes = crate::paths::read_bounded_file(file, MAX_SKILL_STATE_BYTES)
        .map_err(|error| error.to_string())?;
    serde_json::from_slice(&bytes).map_err(|error| error.to_string())
}

fn with_trust_lock<T>(transaction: impl FnOnce() -> Result<T, String>) -> Result<T, String> {
    let dir = states_dir().ok_or_else(|| "cannot determine home directory".to_string())?;
    fs::create_dir_all(&dir).map_err(|error| format!("failed to create states dir: {error}"))?;
    let lock_file = fs::OpenOptions::new()
        .create(true)
        .write(true)
        .truncate(false)
        .open(dir.join(TRUSTED_SKILLS_LOCK))
        .map_err(|error| format!("failed to open skill trust lock: {error}"))?;
    lock_file
        .lock_exclusive()
        .map_err(|error| format!("failed to lock skill trust state: {error}"))?;
    let result = transaction();
    drop(lock_file);
    result
}

fn save_state(state: &TrustedSkillState) -> Result<(), String> {
    let dir = states_dir().ok_or_else(|| "cannot determine home directory".to_string())?;
    let json = serde_json::to_string_pretty(state)
        .map_err(|error| format!("failed to serialize skill trust state: {error}"))?;
    if json.len() as u64 > MAX_SKILL_STATE_BYTES {
        return Err("skill trust state exceeds the 1 MiB limit".to_string());
    }
    let target = dir.join(TRUSTED_SKILLS_STATE);
    let tmp = dir.join(format!(
        ".{TRUSTED_SKILLS_STATE}.{}.tmp",
        uuid::Uuid::new_v4()
    ));
    let mut options = fs::OpenOptions::new();
    options.create_new(true).write(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options
        .open(&tmp)
        .map_err(|error| format!("failed to create temp file: {error}"))?;
    file.write_all(json.as_bytes())
        .and_then(|()| file.sync_all())
        .map_err(|error| {
            let _ = fs::remove_file(&tmp);
            format!("failed to write temp file: {error}")
        })?;
    drop(file);
    fs::rename(&tmp, &target).map_err(|error| {
        let _ = fs::remove_file(&tmp);
        format!("failed to rename temp file: {error}")
    })?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use std::path::PathBuf;

    use super::*;
    use crate::state::TEST_STATE_LOCK;

    struct EnvGuard(Option<std::ffi::OsString>);

    impl EnvGuard {
        fn set(path: &Path) -> Self {
            let previous = std::env::var_os("COSH_STATES_DIR");
            std::env::set_var("COSH_STATES_DIR", path);
            Self(previous)
        }
    }

    impl Drop for EnvGuard {
        fn drop(&mut self) {
            if let Some(previous) = &self.0 {
                std::env::set_var("COSH_STATES_DIR", previous);
            } else {
                std::env::remove_var("COSH_STATES_DIR");
            }
        }
    }

    fn skill(name: &str, path: PathBuf, level: SkillLevel, hash: &str) -> SkillConfig {
        SkillConfig {
            name: name.to_string(),
            description: String::new(),
            allowed_tools: Vec::new(),
            body: "approved preview".to_string(),
            level,
            file_path: path,
            base_dir: PathBuf::new(),
            content_sha256: hash.to_string(),
        }
    }

    #[test]
    fn trust_is_bound_to_source_level_and_content() {
        let _lock = TEST_STATE_LOCK.lock().unwrap();
        let states = tempfile::tempdir().unwrap();
        let _env = EnvGuard::set(states.path());
        let path = states.path().join("SKILL.md");
        std::fs::write(&path, "skill").unwrap();
        let original = skill("demo", path.clone(), SkillLevel::Project, "a");
        assert!(requires_approval(&original));
        trust(&original).unwrap();
        assert!(!requires_approval(&original));
        assert!(requires_approval(&skill(
            "demo",
            path.clone(),
            SkillLevel::Project,
            "b"
        )));
        assert!(requires_approval(&skill(
            "other",
            path.clone(),
            SkillLevel::Project,
            "a"
        )));
        assert!(requires_approval(&skill(
            "demo",
            path,
            SkillLevel::Custom,
            "a"
        )));
        assert!(requires_approval(&skill(
            "demo",
            states.path().join("other.md"),
            SkillLevel::Project,
            "a"
        )));
    }

    #[test]
    fn corrupt_store_does_not_inherit_trust() {
        let _lock = TEST_STATE_LOCK.lock().unwrap();
        let states = tempfile::tempdir().unwrap();
        let _env = EnvGuard::set(states.path());
        std::fs::write(states.path().join(TRUSTED_SKILLS_STATE), "not json").unwrap();
        let skill = skill(
            "demo",
            states.path().join("SKILL.md"),
            SkillLevel::Project,
            "a",
        );
        assert!(requires_approval(&skill));
    }

    #[test]
    fn trust_does_not_overwrite_corrupt_store() {
        let _lock = TEST_STATE_LOCK.lock().unwrap();
        let states = tempfile::tempdir().unwrap();
        let _env = EnvGuard::set(states.path());
        let state_path = states.path().join(TRUSTED_SKILLS_STATE);
        let original = b"not json";
        std::fs::write(&state_path, original).unwrap();
        let skill = skill(
            "demo",
            states.path().join("SKILL.md"),
            SkillLevel::Project,
            "a",
        );

        let error = trust(&skill).unwrap_err();

        assert!(!error.is_empty());
        assert_eq!(std::fs::read(&state_path).unwrap(), original);
    }

    #[test]
    fn user_and_system_skills_do_not_require_first_use_trust() {
        for level in [SkillLevel::User, SkillLevel::System] {
            assert!(!requires_approval(&skill(
                "demo",
                PathBuf::from("/nonexistent/SKILL.md"),
                level,
                "a"
            )));
        }
    }
}
