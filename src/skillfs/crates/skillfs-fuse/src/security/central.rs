//! B1: Central Skill Ledger activation consumer (schema v2).
//!
//! The central ledger store keeps durable artifacts outside every skill
//! tree under `$XDG_DATA_HOME/agent-sec/skill-ledger/store`:
//!
//! ```text
//! store/
//!   skills/<skill-id>/identity.json
//!   skills/<skill-id>/generations/<generation-id>/activation.json
//!   skills/<skill-id>/generations/<generation-id>/snapshots/<version-id>/...
//! ```
//!
//! `activation.json` is a schema-v2 typed locator:
//!
//! ```json
//! {"schemaVersion":2,"skillId":"<32 hex>","generationId":"g000001",
//!  "target":{"kind":"snapshot","versionId":"v000001"}}
//! ```
//!
//! Resolution rules (intentionally strict):
//!
//! * The skill id is derived from the lexical canonical skill path using
//!   the same construction as the Python ledger: SHA-256 over
//!   `b"agent-sec/skill-ledger/skill-id\0"` + canonical path, truncated to
//!   the first 32 hex characters.
//! * `identity.json` must agree with the derived id and the canonical
//!   path, and must name a `g<6 digits>` generation.
//! * The activation contract must be schema 2 and bind the same skill id
//!   and generation. A schema-v1 contract inside the store is rejected:
//!   central mode never falls back to the embedded per-skill contract.
//! * `target: null` maps to [`ActiveTarget::Hidden`].
//! * A snapshot locator must use a canonical `v<6 digits>` version id and
//!   resolve to `snapshots/<version-id>` with no symlink anywhere between
//!   the trusted store root and the snapshot directory.
//! * The resolved snapshot must canonicalize beneath the store root.
//! * Any mismatch or I/O error is surfaced as an [`ActivationError`]; the
//!   caller maps it to hidden through [`fail_safe_hidden`].

use std::path::{Component, Path, PathBuf};

use sha2::{Digest, Sha256};

use super::activation::ActivationError;
use super::activation_reload::ActivationFreshness;
use super::active::ActiveTarget;

/// Directory below `$XDG_DATA_HOME` owned by the vendor namespace.
const DATA_NAMESPACE: [&str; 2] = ["agent-sec", "skill-ledger"];
const STORE_DIR: &str = "store";
const SKILLS_DIR: &str = "skills";
const GENERATIONS_DIR: &str = "generations";
const SNAPSHOTS_DIR: &str = "snapshots";
const IDENTITY_JSON: &str = "identity.json";
const ACTIVATION_JSON: &str = "activation.json";

const IDENTITY_SCHEMA_VERSION: u64 = 2;
/// The only central activation contract schema accepted by B1.
pub const CENTRAL_ACTIVATION_SCHEMA_VERSION: u64 = 2;

const SKILL_ID_DOMAIN: &[u8] = b"agent-sec/skill-ledger/skill-id\0";
const SKILL_ID_LEN: usize = 32;

// ─────────────────────────────────────────────────────────────────────────────
// Store root
// ─────────────────────────────────────────────────────────────────────────────

/// Return the trusted central store root using the Python ledger's XDG
/// rules: `$XDG_DATA_HOME/agent-sec/skill-ledger/store`, falling back to
/// `$HOME/.local/share/agent-sec/skill-ledger/store`.
pub fn central_store_root() -> Option<PathBuf> {
    let data_home = match std::env::var_os("XDG_DATA_HOME") {
        Some(value) if !value.is_empty() => PathBuf::from(value),
        _ => {
            let home = std::env::var_os("HOME").filter(|h| !h.is_empty())?;
            PathBuf::from(home).join(".local/share")
        }
    };
    let mut root = data_home;
    for part in DATA_NAMESPACE {
        root.push(part);
    }
    root.push(STORE_DIR);
    Some(root)
}

// ─────────────────────────────────────────────────────────────────────────────
// CentralStore
// ─────────────────────────────────────────────────────────────────────────────

/// Resolved central store root plus the schema-v2 activation resolver.
#[derive(Debug, Clone)]
pub struct CentralStore {
    root: PathBuf,
}

impl CentralStore {
    pub fn new(root: impl Into<PathBuf>) -> Self {
        Self { root: root.into() }
    }

    /// Build from `XDG_DATA_HOME` / `HOME`; `None` when neither is set.
    pub fn from_env() -> Option<Self> {
        central_store_root().map(Self::new)
    }

    pub fn root(&self) -> &Path {
        &self.root
    }

    /// Resolve the activation state for one physical skill directory.
    pub fn load(&self, skill_dir: &Path) -> Result<ActiveTarget, ActivationError> {
        let canonical = canonical_skill_path(skill_dir)?;
        let canonical_str =
            canonical
                .to_str()
                .ok_or_else(|| ActivationError::CentralContractInvalid {
                    reason: "canonical skill directory is not valid UTF-8".to_string(),
                })?;
        let skill_id = derive_skill_id(canonical_str);

        let skill_root = self.plain_dir(&[SKILLS_DIR, &skill_id], "skill directory")?;
        let identity = self.read_identity(&skill_root.join(IDENTITY_JSON))?;
        if identity.skill_id != skill_id {
            return Err(ActivationError::CentralContractInvalid {
                reason: format!(
                    "identity skillId '{}' does not match derived id '{skill_id}'",
                    identity.skill_id
                ),
            });
        }
        if identity.canonical_skill_dir != canonical_str {
            return Err(ActivationError::CentralContractInvalid {
                reason: format!(
                    "identity canonicalSkillDir '{}' does not match '{canonical_str}'",
                    identity.canonical_skill_dir
                ),
            });
        }

        let generation_root = self.plain_dir(
            &[
                SKILLS_DIR,
                &skill_id,
                GENERATIONS_DIR,
                &identity.generation_id,
            ],
            "generation directory",
        )?;

        let contract = read_json_regular(&generation_root.join(ACTIVATION_JSON))?;
        let contract = ActivationContract::from_value(&contract)?;
        if contract.skill_id != skill_id || contract.generation_id != identity.generation_id {
            return Err(ActivationError::CentralContractInvalid {
                reason: format!(
                    "activation contract binds {}/{} but the store identity is {}/{skill_id}",
                    contract.skill_id, contract.generation_id, identity.generation_id
                ),
            });
        }

        let version_id = match contract.target {
            None => {
                return Ok(ActiveTarget::Hidden {
                    reason: "central activation target is null".to_string(),
                });
            }
            Some(version_id) => version_id,
        };
        if !is_version_id(&version_id) {
            return Err(ActivationError::CentralContractInvalid {
                reason: format!("activation versionId '{version_id}' is not canonical"),
            });
        }

        let snapshot_dir = self.plain_dir(
            &[
                SKILLS_DIR,
                &skill_id,
                GENERATIONS_DIR,
                &identity.generation_id,
                SNAPSHOTS_DIR,
                &version_id,
            ],
            "snapshot directory",
        )?;

        let root_canon = self.root.canonicalize().map_err(ActivationError::Io)?;
        let snapshot_canon = snapshot_dir.canonicalize().map_err(ActivationError::Io)?;
        if !snapshot_canon.starts_with(&root_canon) {
            return Err(ActivationError::SnapshotEscapesSkillDir {
                path: snapshot_canon,
            });
        }

        Ok(ActiveTarget::Snapshot {
            snapshot_dir,
            version: version_id,
        })
    }

    /// Best-effort freshness token over the store artifacts for one skill.
    ///
    /// Covers the generation `activation.json` mtime and the generation
    /// directory ctime. Unresolvable state yields an empty token so polls
    /// keep waiting instead of treating a missing store as fresh.
    pub fn freshness(&self, skill_dir: &Path) -> ActivationFreshness {
        let location = self.locate_generation(skill_dir);
        match location {
            Some(generation_root) => ActivationFreshness::snapshot_of(
                &generation_root,
                &generation_root.join(ACTIVATION_JSON),
            ),
            None => ActivationFreshness::snapshot_of(Path::new(""), Path::new("")),
        }
    }

    fn locate_generation(&self, skill_dir: &Path) -> Option<PathBuf> {
        let canonical = canonical_skill_path(skill_dir).ok()?;
        let canonical_str = canonical.to_str()?;
        let skill_id = derive_skill_id(canonical_str);
        let identity = self
            .read_identity(
                &self
                    .root
                    .join(SKILLS_DIR)
                    .join(&skill_id)
                    .join(IDENTITY_JSON),
            )
            .ok()?;
        if identity.skill_id != skill_id || identity.canonical_skill_dir != canonical_str {
            return None;
        }
        Some(
            self.root
                .join(SKILLS_DIR)
                .join(skill_id)
                .join(GENERATIONS_DIR)
                .join(identity.generation_id),
        )
    }

    fn read_identity(&self, path: &Path) -> Result<StoreIdentity, ActivationError> {
        let value = read_json_regular(path)?;
        StoreIdentity::from_value(&value)
    }

    /// Join `parts` below the store root and require every component to be
    /// a real directory (symlinks are rejected at every level).
    fn plain_dir(&self, parts: &[&str], what: &str) -> Result<PathBuf, ActivationError> {
        let mut current = self.root.clone();
        for part in parts {
            current.push(part);
            let metadata = std::fs::symlink_metadata(&current).map_err(|e| match e.kind() {
                std::io::ErrorKind::NotFound => ActivationError::CentralStoreInvalid {
                    path: current.clone(),
                    reason: format!("{what} is missing"),
                },
                _ => ActivationError::Io(e),
            })?;
            if !metadata.file_type().is_dir() {
                return Err(ActivationError::CentralStoreInvalid {
                    path: current.clone(),
                    reason: format!("{what} is not a plain directory"),
                });
            }
        }
        Ok(current)
    }
}

// ─────────────────────────────────────────────────────────────────────────────
// Store documents
// ─────────────────────────────────────────────────────────────────────────────

struct StoreIdentity {
    skill_id: String,
    canonical_skill_dir: String,
    generation_id: String,
}

impl StoreIdentity {
    fn from_value(value: &serde_json::Value) -> Result<Self, ActivationError> {
        let map = value
            .as_object()
            .ok_or_else(|| ActivationError::CentralContractInvalid {
                reason: "identity.json must be a JSON object".to_string(),
            })?;
        require_schema(map, "identity.json", IDENTITY_SCHEMA_VERSION)?;
        let skill_id = require_string(map, "identity.json", "skillId")?;
        let canonical_skill_dir = require_string(map, "identity.json", "canonicalSkillDir")?;
        let generation_id = require_string(map, "identity.json", "generationId")?;
        if !is_generation_id(&generation_id) {
            return Err(ActivationError::CentralContractInvalid {
                reason: format!("identity generationId '{generation_id}' is not canonical"),
            });
        }
        Ok(Self {
            skill_id,
            canonical_skill_dir,
            generation_id,
        })
    }
}

struct ActivationContract {
    skill_id: String,
    generation_id: String,
    target: Option<String>,
}

impl ActivationContract {
    fn from_value(value: &serde_json::Value) -> Result<Self, ActivationError> {
        let map = value
            .as_object()
            .ok_or_else(|| ActivationError::CentralContractInvalid {
                reason: "activation.json must be a JSON object".to_string(),
            })?;
        require_schema(
            map,
            "activation contract",
            CENTRAL_ACTIVATION_SCHEMA_VERSION,
        )?;
        let skill_id = require_string(map, "activation contract", "skillId")?;
        let generation_id = require_string(map, "activation contract", "generationId")?;
        let target = match map.get("target") {
            Some(serde_json::Value::Null) => None,
            Some(serde_json::Value::Object(target)) => {
                match target.get("kind") {
                    Some(serde_json::Value::String(kind)) if kind == "snapshot" => {}
                    Some(serde_json::Value::String(kind)) => {
                        return Err(ActivationError::InvalidTarget {
                            reason: format!(
                                "central activation target kind '{kind}' is not supported"
                            ),
                        });
                    }
                    _ => {
                        return Err(ActivationError::InvalidTarget {
                            reason: "central activation target kind must be 'snapshot'".to_string(),
                        });
                    }
                }
                match target.get("versionId") {
                    Some(serde_json::Value::String(version_id)) => Some(version_id.clone()),
                    _ => {
                        return Err(ActivationError::InvalidTarget {
                            reason: "central activation target versionId must be a string"
                                .to_string(),
                        });
                    }
                }
            }
            Some(other) => {
                return Err(ActivationError::InvalidTarget {
                    reason: format!(
                        "central activation target must be an object or null, got {other}"
                    ),
                });
            }
            None => {
                return Err(ActivationError::CentralContractInvalid {
                    reason: "activation contract is missing required field 'target'".to_string(),
                });
            }
        };
        Ok(Self {
            skill_id,
            generation_id,
            target,
        })
    }
}

fn require_schema(
    map: &serde_json::Map<String, serde_json::Value>,
    document: &str,
    expected: u64,
) -> Result<(), ActivationError> {
    match map.get("schemaVersion") {
        Some(serde_json::Value::Number(n)) if n.as_u64() == Some(expected) => Ok(()),
        Some(other) => Err(ActivationError::CentralSchemaUnsupported {
            document: document.to_string(),
            got: other.to_string(),
        }),
        None => Err(ActivationError::CentralContractInvalid {
            reason: format!("{document} is missing required field 'schemaVersion'"),
        }),
    }
}

fn require_string(
    map: &serde_json::Map<String, serde_json::Value>,
    document: &str,
    field: &str,
) -> Result<String, ActivationError> {
    match map.get(field) {
        Some(serde_json::Value::String(value)) => Ok(value.clone()),
        _ => Err(ActivationError::CentralContractInvalid {
            reason: format!("{document} field '{field}' must be a string"),
        }),
    }
}

fn read_json_regular(path: &Path) -> Result<serde_json::Value, ActivationError> {
    let metadata = std::fs::symlink_metadata(path).map_err(|e| match e.kind() {
        std::io::ErrorKind::NotFound => ActivationError::CentralStoreInvalid {
            path: path.to_path_buf(),
            reason: "document is missing".to_string(),
        },
        _ => ActivationError::Io(e),
    })?;
    if !metadata.file_type().is_file() {
        return Err(ActivationError::CentralStoreInvalid {
            path: path.to_path_buf(),
            reason: "document is not a plain file".to_string(),
        });
    }
    let text = std::fs::read_to_string(path).map_err(ActivationError::Io)?;
    serde_json::from_str(&text).map_err(|e| ActivationError::InvalidJson {
        reason: format!("{}: {e}", path.display()),
    })
}

// ─────────────────────────────────────────────────────────────────────────────
// Canonical path + skill id
// ─────────────────────────────────────────────────────────────────────────────

/// Absolute, lexically normalized skill path (no symlink resolution),
/// matching Python's `os.path.abspath(os.path.normpath(...))`.
pub fn canonical_skill_path(skill_dir: &Path) -> Result<PathBuf, ActivationError> {
    let absolute = if skill_dir.is_absolute() {
        skill_dir.to_path_buf()
    } else {
        std::env::current_dir()
            .map_err(ActivationError::Io)?
            .join(skill_dir)
    };
    let mut normalized = PathBuf::from("/");
    for component in absolute.components() {
        match component {
            Component::RootDir | Component::CurDir => {}
            Component::ParentDir => {
                normalized.pop();
            }
            Component::Normal(part) => {
                use std::os::unix::ffi::OsStrExt;
                if part.as_bytes().contains(&0) {
                    return Err(ActivationError::CentralContractInvalid {
                        reason: "canonical skill directory must not contain NUL".to_string(),
                    });
                }
                normalized.push(part);
            }
            Component::Prefix(_) => {
                return Err(ActivationError::CentralContractInvalid {
                    reason: "canonical skill directory must be a POSIX path".to_string(),
                });
            }
        }
    }
    Ok(normalized)
}

/// Stable opaque skill id shared with the Python ledger.
pub fn derive_skill_id(canonical: &str) -> String {
    let mut hasher = Sha256::new();
    hasher.update(SKILL_ID_DOMAIN);
    hasher.update(canonical.as_bytes());
    let digest = hasher.finalize();
    use std::fmt::Write as _;
    let mut hex = String::with_capacity(64);
    for byte in digest {
        let _ = write!(hex, "{byte:02x}");
    }
    hex.truncate(SKILL_ID_LEN);
    hex
}

fn is_generation_id(value: &str) -> bool {
    is_prefixed_id(value, b'g')
}

fn is_version_id(value: &str) -> bool {
    is_prefixed_id(value, b'v')
}

fn is_prefixed_id(value: &str, prefix: u8) -> bool {
    let bytes = value.as_bytes();
    bytes.len() == 7 && bytes[0] == prefix && bytes[1..].iter().all(u8::is_ascii_digit)
}

// ─────────────────────────────────────────────────────────────────────────────
// Tests
// ─────────────────────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    const FIXTURE_DIR: &str = "/opt/skills/alpha";
    const FIXTURE_SKILL_ID: &str = "5e276fe2e8ea2697201116d670bbb1be";

    fn write_file(path: &Path, contents: &str) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, contents).unwrap();
    }

    fn write_identity(store: &Path, skill_id: &str, canonical: &str, generation: &str) {
        let payload = serde_json::json!({
            "schemaVersion": 2,
            "skillId": skill_id,
            "canonicalSkillDir": canonical,
            "generationId": generation,
            "installationMarker": "dev=1:ino=2",
            "updatedAt": "2026-01-01T00:00:00+00:00",
        });
        write_file(
            &store.join(SKILLS_DIR).join(skill_id).join(IDENTITY_JSON),
            &payload.to_string(),
        );
    }

    fn write_contract(store: &Path, skill_id: &str, generation: &str, target: serde_json::Value) {
        write_contract_binding(store, skill_id, skill_id, generation, generation, target);
    }

    /// Write the contract file under `dir_skill_id`/`dir_generation` while
    /// binding `bound_skill_id` and `bound_generation` inside the payload.
    fn write_contract_binding(
        store: &Path,
        dir_skill_id: &str,
        bound_skill_id: &str,
        dir_generation: &str,
        bound_generation: &str,
        target: serde_json::Value,
    ) {
        let payload = serde_json::json!({
            "schemaVersion": 2,
            "skillId": bound_skill_id,
            "generationId": bound_generation,
            "target": target,
        });
        write_file(
            &store
                .join(SKILLS_DIR)
                .join(dir_skill_id)
                .join(GENERATIONS_DIR)
                .join(dir_generation)
                .join(ACTIVATION_JSON),
            &payload.to_string(),
        );
    }

    fn snapshot_target(version: &str) -> serde_json::Value {
        serde_json::json!({"kind": "snapshot", "versionId": version})
    }

    /// Build a store fixture registered for `FIXTURE_DIR`.
    fn fixture_store(tmp: &Path) -> CentralStore {
        let store = CentralStore::new(tmp.join("store"));
        write_identity(store.root(), FIXTURE_SKILL_ID, FIXTURE_DIR, "g000001");
        store
    }

    fn fixture_skill_dir(tmp: &Path) -> PathBuf {
        tmp.join("alpha")
    }

    /// `load` canonicalizes its argument; tests pass a stand-in directory and
    /// rewrite the identity/contract to the actual canonical path so the
    /// fixture can live in a tempdir.
    fn retarget_fixture(store: &CentralStore, skill_dir: &Path) -> String {
        let canonical = canonical_skill_path(skill_dir).unwrap();
        let canonical_str = canonical.to_str().unwrap().to_string();
        let skill_id = derive_skill_id(&canonical_str);
        write_identity(store.root(), &skill_id, &canonical_str, "g000001");
        skill_id
    }

    fn make_snapshot(store: &CentralStore, skill_id: &str, generation: &str, version: &str) {
        fs::create_dir_all(
            store
                .root()
                .join(SKILLS_DIR)
                .join(skill_id)
                .join(GENERATIONS_DIR)
                .join(generation)
                .join(SNAPSHOTS_DIR)
                .join(version),
        )
        .unwrap();
    }

    // ─────────────────────────────────────────────────────────────────────
    // Skill id
    // ─────────────────────────────────────────────────────────────────────

    #[test]
    fn skill_id_matches_python_construction() {
        assert_eq!(derive_skill_id(FIXTURE_DIR), FIXTURE_SKILL_ID);
    }

    #[test]
    fn canonical_path_normalizes_lexically() {
        let dir = tempfile::tempdir().unwrap();
        let asset_dir = dir.path().join("alpha");
        fs::create_dir_all(&asset_dir).unwrap();
        let messy = dir.path().join("alpha/./../alpha/");
        assert_eq!(
            canonical_skill_path(&messy).unwrap(),
            canonical_skill_path(&asset_dir).unwrap()
        );
    }

    #[test]
    fn id_validators_reject_noncanonical_values() {
        assert!(is_generation_id("g000001"));
        assert!(is_version_id("v000042"));
        assert!(!is_generation_id("g1"));
        assert!(!is_version_id("v00001a"));
        assert!(!is_version_id("../v000001"));
        assert!(!is_version_id("v000001.snapshot"));
        assert!(!is_generation_id("G000001"));
    }

    // ─────────────────────────────────────────────────────────────────────
    // load
    // ─────────────────────────────────────────────────────────────────────

    #[test]
    fn loads_snapshot_activation() {
        let tmp = tempfile::tempdir().unwrap();
        let store = fixture_store(tmp.path());
        let skill_dir = fixture_skill_dir(tmp.path());
        fs::create_dir_all(&skill_dir).unwrap();
        let skill_id = retarget_fixture(&store, &skill_dir);
        make_snapshot(&store, &skill_id, "g000001", "v000001");
        write_contract(
            store.root(),
            &skill_id,
            "g000001",
            snapshot_target("v000001"),
        );

        let target = store.load(&skill_dir).unwrap();
        match target {
            ActiveTarget::Snapshot {
                snapshot_dir,
                version,
            } => {
                assert_eq!(version, "v000001");
                assert!(snapshot_dir.ends_with("snapshots/v000001"));
            }
            other => panic!("expected Snapshot, got {other:?}"),
        }
    }

    #[test]
    fn null_target_hides() {
        let tmp = tempfile::tempdir().unwrap();
        let store = fixture_store(tmp.path());
        let skill_dir = fixture_skill_dir(tmp.path());
        fs::create_dir_all(&skill_dir).unwrap();
        let skill_id = retarget_fixture(&store, &skill_dir);
        write_contract(store.root(), &skill_id, "g000001", serde_json::Value::Null);

        let target = store.load(&skill_dir).unwrap();
        assert!(matches!(target, ActiveTarget::Hidden { .. }));
    }

    #[test]
    fn unregistered_skill_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let store = CentralStore::new(tmp.path().join("store"));
        let skill_dir = fixture_skill_dir(tmp.path());
        fs::create_dir_all(&skill_dir).unwrap();

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralStoreInvalid { .. }),
            "expected CentralStoreInvalid, got {err:?}"
        );
    }

    #[test]
    fn identity_path_mismatch_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let store = fixture_store(tmp.path());
        let skill_dir = fixture_skill_dir(tmp.path());
        fs::create_dir_all(&skill_dir).unwrap();
        let skill_id = derive_skill_id(canonical_skill_path(&skill_dir).unwrap().to_str().unwrap());
        // Identity binds a different canonical path than the requested skill.
        write_identity(store.root(), &skill_id, "/somewhere/else", "g000001");

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralContractInvalid { .. }),
            "expected CentralContractInvalid, got {err:?}"
        );
    }

    #[test]
    fn v1_contract_in_store_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let store = fixture_store(tmp.path());
        let skill_dir = fixture_skill_dir(tmp.path());
        fs::create_dir_all(&skill_dir).unwrap();
        let skill_id = retarget_fixture(&store, &skill_dir);
        write_file(
            &store
                .root()
                .join(SKILLS_DIR)
                .join(&skill_id)
                .join(GENERATIONS_DIR)
                .join("g000001")
                .join(ACTIVATION_JSON),
            r#"{"schemaVersion":1,"target":null}"#,
        );

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralSchemaUnsupported { .. }),
            "embedded schema must not be accepted from the store, got {err:?}"
        );
    }

    #[test]
    fn contract_skill_id_mismatch_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let store = fixture_store(tmp.path());
        let skill_dir = fixture_skill_dir(tmp.path());
        fs::create_dir_all(&skill_dir).unwrap();
        let skill_id = retarget_fixture(&store, &skill_dir);
        write_contract_binding(
            store.root(),
            &skill_id,
            &"0".repeat(32),
            "g000001",
            "g000001",
            serde_json::Value::Null,
        );

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralContractInvalid { .. }),
            "expected CentralContractInvalid, got {err:?}"
        );
    }

    #[test]
    fn contract_generation_mismatch_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let store = fixture_store(tmp.path());
        let skill_dir = fixture_skill_dir(tmp.path());
        fs::create_dir_all(&skill_dir).unwrap();
        let skill_id = retarget_fixture(&store, &skill_dir);
        write_contract_binding(
            store.root(),
            &skill_id,
            &skill_id,
            "g000001",
            "g000002",
            serde_json::Value::Null,
        );

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralContractInvalid { .. }),
            "expected CentralContractInvalid, got {err:?}"
        );
    }

    #[test]
    fn noncanonical_version_id_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let store = fixture_store(tmp.path());
        let skill_dir = fixture_skill_dir(tmp.path());
        fs::create_dir_all(&skill_dir).unwrap();
        let skill_id = retarget_fixture(&store, &skill_dir);
        write_contract(
            store.root(),
            &skill_id,
            "g000001",
            snapshot_target("../../etc"),
        );

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralContractInvalid { .. }),
            "expected CentralContractInvalid, got {err:?}"
        );
    }

    #[test]
    fn missing_snapshot_directory_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let store = fixture_store(tmp.path());
        let skill_dir = fixture_skill_dir(tmp.path());
        fs::create_dir_all(&skill_dir).unwrap();
        let skill_id = retarget_fixture(&store, &skill_dir);
        write_contract(
            store.root(),
            &skill_id,
            "g000001",
            snapshot_target("v000001"),
        );

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralStoreInvalid { .. }),
            "expected CentralStoreInvalid, got {err:?}"
        );
    }

    #[test]
    fn symlinked_snapshot_directory_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let store = fixture_store(tmp.path());
        let skill_dir = fixture_skill_dir(tmp.path());
        fs::create_dir_all(&skill_dir).unwrap();
        let skill_id = retarget_fixture(&store, &skill_dir);

        let outside = tmp.path().join("outside-snapshot");
        fs::create_dir_all(&outside).unwrap();
        let snapshots = store
            .root()
            .join(SKILLS_DIR)
            .join(&skill_id)
            .join(GENERATIONS_DIR)
            .join("g000001")
            .join(SNAPSHOTS_DIR);
        fs::create_dir_all(&snapshots).unwrap();
        std::os::unix::fs::symlink(&outside, snapshots.join("v000001")).unwrap();
        write_contract(
            store.root(),
            &skill_id,
            "g000001",
            snapshot_target("v000001"),
        );

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralStoreInvalid { .. }),
            "symlinked snapshots must be rejected, got {err:?}"
        );
    }

    #[test]
    fn symlinked_generation_directory_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let store = fixture_store(tmp.path());
        let skill_dir = fixture_skill_dir(tmp.path());
        fs::create_dir_all(&skill_dir).unwrap();
        let skill_id = retarget_fixture(&store, &skill_dir);

        let outside = tmp.path().join("outside-generation");
        fs::create_dir_all(&outside).unwrap();
        let generations = store
            .root()
            .join(SKILLS_DIR)
            .join(&skill_id)
            .join(GENERATIONS_DIR);
        fs::create_dir_all(&generations).unwrap();
        std::os::unix::fs::symlink(&outside, generations.join("g000001")).unwrap();

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralStoreInvalid { .. }),
            "symlinked generations must be rejected, got {err:?}"
        );
    }

    // ─────────────────────────────────────────────────────────────────────
    // freshness
    // ─────────────────────────────────────────────────────────────────────

    #[test]
    fn freshness_tracks_generation_activation_mtime() {
        let tmp = tempfile::tempdir().unwrap();
        let store = fixture_store(tmp.path());
        let skill_dir = fixture_skill_dir(tmp.path());
        fs::create_dir_all(&skill_dir).unwrap();
        let skill_id = retarget_fixture(&store, &skill_dir);
        write_contract(store.root(), &skill_id, "g000001", serde_json::Value::Null);

        let baseline = store.freshness(&skill_dir);
        assert!(baseline.json_mtime.is_some());

        std::thread::sleep(std::time::Duration::from_millis(20));
        write_contract(
            store.root(),
            &skill_id,
            "g000001",
            snapshot_target("v000001"),
        );
        let current = store.freshness(&skill_dir);
        assert!(
            baseline.has_advanced(&current),
            "rewriting the store contract must advance freshness: {baseline:?} -> {current:?}"
        );
    }

    #[test]
    fn freshness_is_empty_for_unregistered_skill() {
        let tmp = tempfile::tempdir().unwrap();
        let store = CentralStore::new(tmp.path().join("store"));
        let skill_dir = fixture_skill_dir(tmp.path());
        fs::create_dir_all(&skill_dir).unwrap();

        let freshness = store.freshness(&skill_dir);
        assert!(freshness.json_mtime.is_none());
        assert!(freshness.dir_ctime.is_none());
    }
}
