//! Unified component state management.
//!
//! Manages legacy component disabled sets for hooks and skills. Extension state
//! uses the versioned store in `crate::extension::state`.

use std::collections::HashSet;
use std::fs;
use std::path::PathBuf;

use serde::{Deserialize, Serialize};

use crate::skill::COPILOT_CONFIG_DIR;

#[cfg(test)]
pub(crate) static TEST_STATE_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

/// Sub-directory under `~/.copilot-shell/` containing state files.
const STATES_DIR: &str = "states";

/// State file shared with the versioned extension state owner.
pub const EXTENSIONS_STATE: &str = "extensions.json";
/// State file for hook enable/disable status.
pub const HOOKS_STATE: &str = "hooks.json";
/// State file for skill enable/disable status.
pub const SKILLS_STATE: &str = "skills.json";
/// State file for configured MCP servers disabled by the user.
pub const MCP_SERVERS_STATE: &str = "mcp-servers.json";

/// Unified state file schema: `{ "disabled": ["name1", "name2"] }`.
#[derive(Debug, Clone, Serialize, Deserialize, Default)]
struct ComponentState {
    #[serde(default)]
    disabled: Vec<String>,
}

/// Returns the states directory path: `~/.copilot-shell/states/`.
/// Can be overridden via the `COSH_STATES_DIR` environment variable (for testing).
pub fn states_dir() -> Option<PathBuf> {
    if let Ok(override_dir) = std::env::var("COSH_STATES_DIR") {
        return Some(PathBuf::from(override_dir));
    }
    std::env::var_os("COSH_HOME")
        .filter(|home| !home.is_empty())
        .map(PathBuf::from)
        .or_else(|| dirs::home_dir().map(|home| home.join(COPILOT_CONFIG_DIR)))
        .map(|home| home.join(STATES_DIR))
}

/// Load the disabled set from a state file.
///
/// A missing file yields an empty set, but a corrupt or unreadable file is
/// also reported as empty. Callers that must not silently drop persisted
/// disable intent (hooks, skills, MCP enable/disable) use
/// [`load_disabled_checked`] instead so state corruption surfaces as an error.
pub fn load_disabled(filename: &str) -> HashSet<String> {
    let Some(dir) = states_dir() else {
        return HashSet::new();
    };
    let path = dir.join(filename);
    match fs::read_to_string(&path) {
        Ok(content) => {
            let state: ComponentState = serde_json::from_str(&content).unwrap_or_default();
            state.disabled.into_iter().collect()
        }
        Err(_) => HashSet::new(),
    }
}

/// Why a disabled-set state file could not be loaded.
#[derive(Debug)]
pub(crate) enum DisabledStateError {
    /// The file was read but is not valid state JSON.
    Corrupt {
        filename: String,
        error: serde_json::Error,
    },
    /// The file could not be read at all: wrong file type, permissions, or
    /// size limit. Its contents are unknown, so it must not be described as
    /// corrupt or recommended for removal.
    Unreadable {
        filename: String,
        error: std::io::Error,
    },
}

impl DisabledStateError {
    /// One-line cause for user-facing diagnostics, naming the failure class.
    pub(crate) fn summary(&self) -> String {
        match self {
            Self::Corrupt { filename, error } => {
                format!("state file {filename} is corrupt: {error}")
            }
            Self::Unreadable { filename, error } => {
                format!("state file {filename} cannot be read: {error}")
            }
        }
    }
}

impl std::fmt::Display for DisabledStateError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let (filename, error) = match self {
            Self::Corrupt { filename, error } => (filename, error.to_string()),
            Self::Unreadable { filename, error } => (filename, error.to_string()),
        };
        write!(f, "cannot read component state {filename}: {error}")
    }
}

impl From<DisabledStateError> for String {
    fn from(error: DisabledStateError) -> Self {
        error.to_string()
    }
}

pub(crate) fn load_disabled_checked(filename: &str) -> Result<HashSet<String>, DisabledStateError> {
    const MAX_STATE_BYTES: u64 = 1024 * 1024;
    let unreadable = |error: std::io::Error| DisabledStateError::Unreadable {
        filename: filename.to_string(),
        error,
    };
    let Some(dir) = states_dir() else {
        return Ok(HashSet::new());
    };
    let path = dir.join(filename);
    let Some(file) = crate::paths::open_optional_regular_file(&path).map_err(unreadable)? else {
        return Ok(HashSet::new());
    };
    let bytes = crate::paths::read_bounded_file(file, MAX_STATE_BYTES).map_err(unreadable)?;
    let state: ComponentState =
        serde_json::from_slice(&bytes).map_err(|error| DisabledStateError::Corrupt {
            filename: filename.to_string(),
            error,
        })?;
    Ok(state.disabled.into_iter().collect())
}

/// Atomically save the disabled set to a state file.
/// Creates the states directory if it does not exist.
pub fn save_disabled(filename: &str, disabled: &HashSet<String>) -> Result<(), String> {
    let dir = states_dir().ok_or_else(|| "cannot determine home directory".to_string())?;

    // Ensure directory exists
    fs::create_dir_all(&dir).map_err(|e| format!("failed to create states dir: {e}"))?;

    let mut sorted: Vec<&String> = disabled.iter().collect();
    sorted.sort();
    let state = ComponentState {
        disabled: sorted.into_iter().cloned().collect(),
    };
    let json = serde_json::to_string_pretty(&state)
        .map_err(|e| format!("failed to serialize state: {e}"))?;

    // Atomic write: write to temp file, then rename
    let target = dir.join(filename);
    let tmp = dir.join(format!(".{filename}.tmp"));
    fs::write(&tmp, json.as_bytes()).map_err(|e| format!("failed to write temp file: {e}"))?;
    fs::rename(&tmp, &target).map_err(|e| format!("failed to rename temp file: {e}"))?;

    Ok(())
}

/// Add a name to the disabled set of a state file.
///
/// Fails without writing when the existing state file is corrupt, so an
/// unreadable file is never overwritten with a state that silently drops the
/// previously persisted disabled names.
pub fn add_disabled(filename: &str, name: &str) -> Result<(), String> {
    let mut disabled = load_disabled_checked(filename)?;
    disabled.insert(name.to_string());
    save_disabled(filename, &disabled)
}

/// Remove a name from the disabled set of a state file.
///
/// Fails without writing when the existing state file is corrupt.
pub fn remove_disabled(filename: &str, name: &str) -> Result<(), String> {
    let mut disabled = load_disabled_checked(filename)?;
    disabled.remove(name);
    save_disabled(filename, &disabled)
}

/// Remove a set of names from the disabled set of a state file.
///
/// Fails without writing when the existing state file is corrupt.
pub fn remove_disabled_set(filename: &str, names: &HashSet<String>) -> Result<(), String> {
    let mut disabled = load_disabled_checked(filename)?;
    for name in names {
        disabled.remove(name);
    }
    save_disabled(filename, &disabled)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Helper: set COSH_STATES_DIR to a unique temp directory for this test.
    fn isolated_states_dir() -> tempfile::TempDir {
        let tmp = tempfile::tempdir().unwrap();
        std::env::set_var("COSH_STATES_DIR", tmp.path());
        tmp
    }

    #[test]
    fn load_missing_file_returns_empty() {
        let _lock = TEST_STATE_LOCK.lock().unwrap();
        let _tmp = isolated_states_dir();
        let result = load_disabled("nonexistent.json");
        assert!(result.is_empty());
    }

    #[test]
    fn save_and_load_roundtrip() {
        let _lock = TEST_STATE_LOCK.lock().unwrap();
        let _tmp = isolated_states_dir();
        let mut disabled = HashSet::new();
        disabled.insert("foo".to_string());
        disabled.insert("bar".to_string());

        save_disabled("test.json", &disabled).unwrap();
        let loaded = load_disabled("test.json");
        assert_eq!(loaded, disabled);
    }

    #[test]
    fn add_and_remove() {
        let _lock = TEST_STATE_LOCK.lock().unwrap();
        let _tmp = isolated_states_dir();
        add_disabled("test.json", "alpha").unwrap();
        add_disabled("test.json", "beta").unwrap();

        let loaded = load_disabled("test.json");
        assert!(loaded.contains("alpha"));
        assert!(loaded.contains("beta"));

        remove_disabled("test.json", "alpha").unwrap();
        let loaded = load_disabled("test.json");
        assert!(!loaded.contains("alpha"));
        assert!(loaded.contains("beta"));
    }

    #[test]
    fn remove_disabled_set_removes_multiple() {
        let _lock = TEST_STATE_LOCK.lock().unwrap();
        let _tmp = isolated_states_dir();
        add_disabled("test.json", "a").unwrap();
        add_disabled("test.json", "b").unwrap();
        add_disabled("test.json", "c").unwrap();

        let to_remove: HashSet<String> = ["a".to_string(), "c".to_string()].into_iter().collect();
        remove_disabled_set("test.json", &to_remove).unwrap();

        let loaded = load_disabled("test.json");
        assert!(!loaded.contains("a"));
        assert!(loaded.contains("b"));
        assert!(!loaded.contains("c"));
    }

    #[test]
    fn idempotent_add() {
        let _lock = TEST_STATE_LOCK.lock().unwrap();
        let _tmp = isolated_states_dir();
        add_disabled("test.json", "x").unwrap();
        add_disabled("test.json", "x").unwrap();

        let loaded = load_disabled("test.json");
        assert_eq!(loaded.len(), 1);
    }

    #[test]
    fn corrupt_state_file_fails_checked_load_and_is_never_overwritten() {
        let _lock = TEST_STATE_LOCK.lock().unwrap();
        let _tmp = isolated_states_dir();
        add_disabled("test.json", "guard-x").unwrap();
        let corrupt = "{broken";
        let path = states_dir().unwrap().join("test.json");
        std::fs::write(&path, corrupt).unwrap();

        let error = load_disabled_checked("test.json").unwrap_err();
        assert!(
            matches!(error, DisabledStateError::Corrupt { .. }),
            "parse failure must be classified corrupt: {error}"
        );
        assert!(error.to_string().contains("test.json"), "{error}");
        assert!(
            error.summary().contains("is corrupt"),
            "{}",
            error.summary()
        );

        // Lossy load still yields an empty set for legacy readers.
        assert!(load_disabled("test.json").is_empty());

        let to_remove: HashSet<String> = ["guard-x".to_string()].into_iter().collect();
        for result in [
            add_disabled("test.json", "other"),
            remove_disabled("test.json", "guard-x"),
            remove_disabled_set("test.json", &to_remove),
        ] {
            assert!(result.is_err());
        }
        // A corrupt file must never be silently replaced with an empty state.
        assert_eq!(std::fs::read_to_string(&path).unwrap(), corrupt);
    }

    #[test]
    fn unreadable_state_file_is_not_reported_as_corrupt() {
        let _lock = TEST_STATE_LOCK.lock().unwrap();
        let _tmp = isolated_states_dir();
        // A directory in place of the state file fails before any parsing.
        let path = states_dir().unwrap().join("test.json");
        std::fs::create_dir_all(&path).unwrap();

        let error = load_disabled_checked("test.json").unwrap_err();
        assert!(
            matches!(error, DisabledStateError::Unreadable { .. }),
            "non-parse failure must not be classified corrupt: {error}"
        );
        let summary = error.summary();
        assert!(summary.contains("cannot be read"), "{summary}");
        assert!(!summary.contains("corrupt"), "{summary}");
        assert!(add_disabled("test.json", "x").is_err());
        assert!(path.is_dir(), "an unreadable path must be left untouched");
    }
}
