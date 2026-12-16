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

use std::collections::BTreeMap;
use std::fs::File;
use std::io::Read as _;
use std::os::unix::fs::MetadataExt as _;
use std::path::{Component, Path, PathBuf};

use base64::Engine as _;
use base64::engine::general_purpose::STANDARD;
use ring::signature::{ED25519, UnparsedPublicKey};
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
const INSTALLATION_JSON: &str = "installation.json";
const VERSIONS_DIR: &str = "versions";
const TRUST_JSON: &str = "trust.json";
const TRUST_SCHEMA_VERSION: u64 = 1;
const INSTALLATION_SCHEMA_VERSION: u64 = 1;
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
        self.load_for(skill_dir, skill_dir)
    }

    /// Resolve using separate physical I/O and canonical identity paths.
    ///
    /// Installation continuation is validated against the physical directory,
    /// while the skill id and identity binding use the canonical source path.
    pub fn load_for(
        &self,
        physical_skill_dir: &Path,
        canonical_skill_dir: &Path,
    ) -> Result<ActiveTarget, ActivationError> {
        let canonical = canonical_skill_path(canonical_skill_dir)?;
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
        verify_installation(physical_skill_dir, &identity.installation_id)?;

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
        let trust = self.read_trust()?;
        let generation_versions = self.plain_dir(
            &[
                SKILLS_DIR,
                &skill_id,
                GENERATIONS_DIR,
                &identity.generation_id,
                VERSIONS_DIR,
            ],
            "versions directory",
        )?;
        verify_version_evidence(
            &generation_versions.join(format!("{version_id}.json")),
            &trust,
            &version_id,
            canonical_str,
            &snapshot_dir,
        )?;

        Ok(ActiveTarget::Snapshot {
            snapshot_dir,
            version: version_id,
        })
    }

    /// Freshness token over the store artifacts for one skill.
    ///
    /// The token is owned by the physical skill directory so reload polls keep
    /// matching the mount owner, while changes are sampled from the identity,
    /// contract and store directory. Disappearance or corruption of identity
    /// state therefore advances freshness and forces an explicit rejecting load.
    pub fn freshness(&self, skill_dir: &Path) -> ActivationFreshness {
        self.freshness_for(skill_dir, skill_dir)
    }

    pub fn freshness_for(
        &self,
        physical_skill_dir: &Path,
        canonical_skill_dir: &Path,
    ) -> ActivationFreshness {
        let canonical = match canonical_skill_path(canonical_skill_dir) {
            Ok(path) => path,
            Err(_) => {
                return ActivationFreshness::snapshot_central(
                    physical_skill_dir,
                    Path::new(""),
                    Path::new(""),
                    Path::new(""),
                );
            }
        };
        let canonical_str = match canonical.to_str() {
            Some(value) => value,
            None => {
                return ActivationFreshness::snapshot_central(
                    physical_skill_dir,
                    Path::new(""),
                    Path::new(""),
                    Path::new(""),
                );
            }
        };
        let skill_id = derive_skill_id(canonical_str);
        let skill_root = self.root.join(SKILLS_DIR).join(&skill_id);
        let identity_path = skill_root.join(IDENTITY_JSON);
        let contract_path = match self.read_identity(&identity_path) {
            Ok(identity)
                if identity.skill_id == skill_id
                    && identity.canonical_skill_dir == canonical_str =>
            {
                skill_root
                    .join(GENERATIONS_DIR)
                    .join(&identity.generation_id)
                    .join(ACTIVATION_JSON)
            }
            _ => identity_path.clone(),
        };
        ActivationFreshness::snapshot_central(
            physical_skill_dir,
            &skill_root,
            &identity_path,
            &contract_path,
        )
    }

    fn read_trust(&self) -> Result<TrustAnchor, ActivationError> {
        let value = read_json_regular(&self.root.join(TRUST_JSON))?;
        TrustAnchor::from_value(&value)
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
    installation_id: String,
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
        let installation_id = require_string(map, "identity.json", "installationId")?;
        if !is_installation_id(&installation_id) {
            return Err(ActivationError::CentralContractInvalid {
                reason: "identity installationId is not canonical".to_string(),
            });
        }
        Ok(Self {
            skill_id,
            canonical_skill_dir,
            generation_id,
            installation_id,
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

struct TrustAnchor {
    public_key: Vec<u8>,
    fingerprint: String,
}

impl TrustAnchor {
    fn from_value(value: &serde_json::Value) -> Result<Self, ActivationError> {
        let map = value
            .as_object()
            .ok_or_else(|| ActivationError::CentralContractInvalid {
                reason: "trust.json must be a JSON object".to_string(),
            })?;
        require_schema(map, "trust.json", TRUST_SCHEMA_VERSION)?;
        if require_string(map, "trust.json", "algorithm")? != "ed25519" {
            return Err(ActivationError::CentralContractInvalid {
                reason: "trust.json algorithm must be ed25519".to_string(),
            });
        }
        let encoded = require_string(map, "trust.json", "publicKey")?;
        let public_key =
            STANDARD
                .decode(encoded)
                .map_err(|_| ActivationError::CentralContractInvalid {
                    reason: "trust.json publicKey is not base64".to_string(),
                })?;
        if public_key.len() != 32 {
            return Err(ActivationError::CentralContractInvalid {
                reason: "trust.json publicKey must be 32 bytes".to_string(),
            });
        }
        let fingerprint = format!("sha256:{:x}", Sha256::digest(&public_key));
        if require_string(map, "trust.json", "keyFingerprint")? != fingerprint {
            return Err(ActivationError::CentralContractInvalid {
                reason: "trust.json keyFingerprint does not match publicKey".to_string(),
            });
        }
        Ok(Self {
            public_key,
            fingerprint,
        })
    }
}

fn verify_installation(skill_dir: &Path, expected_id: &str) -> Result<(), ActivationError> {
    let meta_dir = skill_dir.join(".skill-meta");
    let meta = std::fs::symlink_metadata(&meta_dir).map_err(|e| match e.kind() {
        std::io::ErrorKind::NotFound => ActivationError::CentralContractInvalid {
            reason: "skill installation metadata directory is missing".to_string(),
        },
        _ => ActivationError::Io(e),
    })?;
    if !meta.file_type().is_dir() || meta.file_type().is_symlink() {
        return Err(ActivationError::CentralContractInvalid {
            reason: "skill installation metadata is not a plain directory".to_string(),
        });
    }
    let value = read_json_regular(&meta_dir.join(INSTALLATION_JSON))?;
    let map = value
        .as_object()
        .ok_or_else(|| ActivationError::CentralContractInvalid {
            reason: "installation.json must be a JSON object".to_string(),
        })?;
    require_schema(map, "installation.json", INSTALLATION_SCHEMA_VERSION)?;
    let installation_id = require_string(map, "installation.json", "installationId")?;
    if !is_installation_id(&installation_id) {
        return Err(ActivationError::CentralContractInvalid {
            reason: "installation.json installationId is not canonical".to_string(),
        });
    }
    let location = format!("dev={}:ino={}", meta.dev(), meta.ino());
    if require_string(map, "installation.json", "location")? != location {
        return Err(ActivationError::CentralContractInvalid {
            reason: "installation.json location does not match the physical skill directory"
                .to_string(),
        });
    }
    if installation_id != expected_id {
        return Err(ActivationError::CentralContractInvalid {
            reason: "installationId does not match the central identity continuation".to_string(),
        });
    }
    Ok(())
}

fn verify_version_evidence(
    manifest_path: &Path,
    trust: &TrustAnchor,
    version_id: &str,
    canonical_skill_dir: &str,
    snapshot_dir: &Path,
) -> Result<(), ActivationError> {
    let value = read_json_regular(manifest_path)?;
    let map = value
        .as_object()
        .ok_or_else(|| ActivationError::CentralContractInvalid {
            reason: "version evidence must be a JSON object".to_string(),
        })?;
    if map.get("version").and_then(serde_json::Value::as_u64) != Some(2) {
        return Err(ActivationError::CentralContractInvalid {
            reason: "version evidence schema is not 2".to_string(),
        });
    }
    if require_string(map, "version evidence", "versionId")? != version_id {
        return Err(ActivationError::CentralContractInvalid {
            reason: "version evidence versionId does not match the activation target".to_string(),
        });
    }
    if require_string(map, "version evidence", "canonicalSkillDir")? != canonical_skill_dir {
        return Err(ActivationError::CentralContractInvalid {
            reason: "version evidence canonicalSkillDir does not match the skill".to_string(),
        });
    }
    let manifest_hash = require_string(map, "version evidence", "manifestHash")?;
    let signature = map
        .get("signature")
        .and_then(serde_json::Value::as_object)
        .ok_or_else(|| ActivationError::CentralContractInvalid {
            reason: "version evidence signature is missing".to_string(),
        })?;
    if signature
        .get("algorithm")
        .and_then(serde_json::Value::as_str)
        != Some("ed25519")
        || signature
            .get("keyFingerprint")
            .and_then(serde_json::Value::as_str)
            != Some(trust.fingerprint.as_str())
    {
        return Err(ActivationError::CentralContractInvalid {
            reason: "version evidence is not bound to the store trust anchor".to_string(),
        });
    }
    let signature_bytes = STANDARD
        .decode(
            signature
                .get("value")
                .and_then(serde_json::Value::as_str)
                .ok_or_else(|| ActivationError::CentralContractInvalid {
                    reason: "version evidence signature value is missing".to_string(),
                })?,
        )
        .map_err(|_| ActivationError::CentralContractInvalid {
            reason: "version evidence signature is not base64".to_string(),
        })?;
    let digest = manifest_digest(&value)?;
    if digest != manifest_hash {
        return Err(ActivationError::CentralContractInvalid {
            reason: "version evidence manifestHash does not match its content".to_string(),
        });
    }
    UnparsedPublicKey::new(&ED25519, &trust.public_key)
        .verify(manifest_hash.as_bytes(), &signature_bytes)
        .map_err(|_| ActivationError::CentralContractInvalid {
            reason: "version evidence signature does not verify".to_string(),
        })?;
    let expected = map
        .get("fileHashes")
        .and_then(serde_json::Value::as_object)
        .ok_or_else(|| ActivationError::CentralContractInvalid {
            reason: "version evidence fileHashes is missing".to_string(),
        })?
        .iter()
        .map(|(path, digest)| {
            digest
                .as_str()
                .map(|digest| (path.clone(), digest.to_string()))
                .ok_or_else(|| ActivationError::CentralContractInvalid {
                    reason: "fileHashes entry is not a string".to_string(),
                })
        })
        .collect::<Result<BTreeMap<_, _>, _>>()?;
    let canonical_name = Path::new(canonical_skill_dir)
        .file_name()
        .and_then(|name| name.to_str())
        .ok_or_else(|| ActivationError::CentralContractInvalid {
            reason: "canonical skill directory has no name".to_string(),
        })?;
    if require_string(map, "version evidence", "skillName")? != canonical_name {
        return Err(ActivationError::CentralContractInvalid {
            reason: "version evidence skillName does not match the skill directory".to_string(),
        });
    }
    let actual = hash_snapshot(snapshot_dir)?;
    if actual != expected || !actual.contains_key("SKILL.md") {
        return Err(ActivationError::CentralContractInvalid {
            reason: "snapshot content does not match the signed version evidence".to_string(),
        });
    }
    Ok(())
}

fn manifest_digest(value: &serde_json::Value) -> Result<String, ActivationError> {
    let mut unsigned = value.clone();
    if let Some(object) = unsigned.as_object_mut() {
        object.remove("manifestHash");
        object.remove("signature");
    }
    let canonical = canonical_json(&unsigned);
    let bytes = serde_json::to_vec(&canonical).map_err(|error| ActivationError::InvalidJson {
        reason: format!("cannot canonicalize version evidence: {error}"),
    })?;
    Ok(format!("sha256:{:x}", Sha256::digest(bytes)))
}

fn canonical_json(value: &serde_json::Value) -> serde_json::Value {
    match value {
        serde_json::Value::Object(map) => {
            let mut keys: Vec<_> = map.keys().cloned().collect();
            keys.sort();
            let mut sorted = serde_json::Map::new();
            for key in keys {
                if let Some(entry) = map.get(&key) {
                    sorted.insert(key, canonical_json(entry));
                }
            }
            serde_json::Value::Object(sorted)
        }
        serde_json::Value::Array(items) => {
            serde_json::Value::Array(items.iter().map(canonical_json).collect())
        }
        other => other.clone(),
    }
}

fn hash_snapshot(root: &Path) -> Result<BTreeMap<String, String>, ActivationError> {
    fn walk(
        dir: &Path,
        prefix: &str,
        hashes: &mut BTreeMap<String, String>,
    ) -> Result<(), ActivationError> {
        let entries = std::fs::read_dir(dir).map_err(ActivationError::Io)?;
        for entry in entries {
            let entry = entry.map_err(ActivationError::Io)?;
            let name = entry.file_name();
            let name_str =
                name.to_str()
                    .ok_or_else(|| ActivationError::CentralContractInvalid {
                        reason: "snapshot path is not UTF-8".to_string(),
                    })?;
            if matches!(name_str, ".git" | ".skill-meta") {
                return Err(ActivationError::CentralContractInvalid {
                    reason: "snapshot contains excluded metadata".to_string(),
                });
            }
            let relative = if prefix.is_empty() {
                name_str.to_string()
            } else {
                format!("{prefix}/{name_str}")
            };
            let path = dir.join(&name);
            let metadata = std::fs::symlink_metadata(&path).map_err(ActivationError::Io)?;
            if metadata.file_type().is_symlink() {
                return Err(ActivationError::CentralContractInvalid {
                    reason: "snapshot contains a symbolic link".to_string(),
                });
            }
            if metadata.file_type().is_dir() {
                walk(&path, &relative, hashes)?;
            } else if metadata.file_type().is_file() {
                let mut file = File::open(&path).map_err(ActivationError::Io)?;
                let mut hasher = Sha256::new();
                let mut buffer = [0_u8; 8192];
                loop {
                    let count = file.read(&mut buffer).map_err(ActivationError::Io)?;
                    if count == 0 {
                        break;
                    }
                    hasher.update(&buffer[..count]);
                }
                hashes.insert(relative, format!("sha256:{:x}", hasher.finalize()));
            } else {
                return Err(ActivationError::CentralContractInvalid {
                    reason: format!("snapshot contains a special file: {relative}"),
                });
            }
        }
        Ok(())
    }
    let mut hashes = BTreeMap::new();
    walk(root, "", &mut hashes)?;
    Ok(hashes)
}

fn is_installation_id(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|byte| byte.is_ascii_hexdigit())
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
pub(crate) mod fixtures {
    use super::*;
    use base64::engine::general_purpose::STANDARD;
    use ring::signature::{Ed25519KeyPair, KeyPair};
    use sha2::{Digest, Sha256};
    use std::collections::BTreeMap;
    use std::fs;

    pub(crate) const TEST_INSTALLATION_ID: &str =
        "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

    pub(crate) fn write_file(path: &Path, contents: &str) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, contents).unwrap();
    }

    pub(crate) fn test_key() -> Ed25519KeyPair {
        Ed25519KeyPair::from_seed_unchecked(&[0x42; 32]).unwrap()
    }

    pub(crate) fn fingerprint(key: &Ed25519KeyPair) -> String {
        format!("sha256:{:x}", Sha256::digest(key.public_key().as_ref()))
    }

    pub(crate) fn write_trust(store: &Path) {
        let key = test_key();
        let payload = serde_json::json!({
            "schemaVersion": 1,
            "algorithm": "ed25519",
            "publicKey": STANDARD.encode(key.public_key().as_ref()),
            "keyFingerprint": fingerprint(&key),
        });
        write_file(&store.join(TRUST_JSON), &payload.to_string());
    }

    pub(crate) fn write_installation(skill_dir: &Path, id: &str) {
        let meta_dir = skill_dir.join(".skill-meta");
        fs::create_dir_all(&meta_dir).unwrap();
        let meta = fs::symlink_metadata(&meta_dir).unwrap();
        let payload = serde_json::json!({
            "schemaVersion": 1,
            "installationId": id,
            "location": format!("dev={}:ino={}", meta.dev(), meta.ino()),
            "createdAt": "2026-01-01T00:00:00+00:00",
        });
        write_file(&meta_dir.join(INSTALLATION_JSON), &payload.to_string());
    }

    pub(crate) fn write_installation_location(skill_dir: &Path, id: &str, location: &str) {
        let payload = serde_json::json!({
            "schemaVersion": 1,
            "installationId": id,
            "location": location,
            "createdAt": "2026-01-01T00:00:00+00:00",
        });
        write_file(
            &skill_dir.join(".skill-meta").join(INSTALLATION_JSON),
            &payload.to_string(),
        );
    }

    pub(crate) fn write_identity(
        store: &Path,
        skill_id: &str,
        canonical: &str,
        generation: &str,
        installation_id: &str,
    ) {
        let payload = serde_json::json!({
            "schemaVersion": 2,
            "skillId": skill_id,
            "canonicalSkillDir": canonical,
            "generationId": generation,
            "installationId": installation_id,
            "updatedAt": "2026-01-01T00:00:00+00:00",
        });
        write_file(
            &store.join(SKILLS_DIR).join(skill_id).join(IDENTITY_JSON),
            &payload.to_string(),
        );
    }

    pub(crate) fn write_contract(
        store: &Path,
        skill_id: &str,
        generation: &str,
        target: serde_json::Value,
    ) {
        write_contract_binding(store, skill_id, skill_id, generation, generation, target);
    }

    pub(crate) fn write_contract_binding(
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

    pub(crate) fn snapshot_target(version: &str) -> serde_json::Value {
        serde_json::json!({"kind": "snapshot", "versionId": version})
    }

    pub(crate) fn write_manifest(
        store: &Path,
        skill_id: &str,
        generation: &str,
        version: &str,
        canonical: &str,
        skill_name: &str,
        hashes: BTreeMap<String, String>,
    ) {
        let key = test_key();
        let mut manifest = serde_json::json!({
            "version": 2,
            "versionId": version,
            "previousVersionId": null,
            "canonicalSkillDir": canonical,
            "skillName": skill_name,
            "fileHashes": hashes,
            "scans": [],
            "scanStatus": "none",
            "userDecision": null,
            "policy": "warning",
            "createdAt": "2026-01-01T00:00:00.000000+00:00",
            "updatedAt": "2026-01-01T00:00:00.000000+00:00",
            "previousManifestSignature": null,
        });
        let hash = super::manifest_digest(&manifest).unwrap();
        let signature = STANDARD.encode(key.sign(hash.as_bytes()).as_ref());
        manifest["manifestHash"] = serde_json::json!(hash);
        manifest["signature"] = serde_json::json!({
            "algorithm": "ed25519",
            "value": signature,
            "keyFingerprint": fingerprint(&key),
        });
        write_file(
            &store
                .join(SKILLS_DIR)
                .join(skill_id)
                .join(GENERATIONS_DIR)
                .join(generation)
                .join(VERSIONS_DIR)
                .join(format!("{version}.json")),
            &manifest.to_string(),
        );
    }

    pub(crate) fn snapshot_path(
        store: &CentralStore,
        skill_id: &str,
        generation: &str,
        version: &str,
    ) -> PathBuf {
        store
            .root()
            .join(SKILLS_DIR)
            .join(skill_id)
            .join(GENERATIONS_DIR)
            .join(generation)
            .join(SNAPSHOTS_DIR)
            .join(version)
    }

    pub(crate) fn create_snapshot(
        store: &CentralStore,
        skill_dir: &Path,
        skill_id: &str,
        generation: &str,
        version: &str,
        files: &[(&str, &str)],
    ) {
        let root = snapshot_path(store, skill_id, generation, version);
        let mut hashes = BTreeMap::new();
        for (relative, contents) in files {
            write_file(&root.join(relative), contents);
            hashes.insert(
                (*relative).to_string(),
                format!("sha256:{:x}", Sha256::digest(contents.as_bytes())),
            );
        }
        let canonical = canonical_skill_path(skill_dir).unwrap();
        let canonical_str = canonical.to_str().unwrap().to_string();
        let skill_name = canonical
            .file_name()
            .and_then(|name| name.to_str())
            .unwrap()
            .to_string();
        write_manifest(
            store.root(),
            skill_id,
            generation,
            version,
            &canonical_str,
            &skill_name,
            hashes,
        );
    }
}

#[cfg(test)]
mod tests {
    use super::fixtures::*;
    use super::*;
    use std::fs;

    const FIXTURE_DIR: &str = "/opt/skills/alpha";
    const FIXTURE_SKILL_ID: &str = "5e276fe2e8ea2697201116d670bbb1be";

    /// Build a store fixture registered for `FIXTURE_DIR`.
    fn fixture_store(tmp: &Path) -> CentralStore {
        CentralStore::new(tmp.join("store"))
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
        write_installation(skill_dir, TEST_INSTALLATION_ID);
        write_trust(store.root());
        write_identity(
            store.root(),
            &skill_id,
            &canonical_str,
            "g000001",
            TEST_INSTALLATION_ID,
        );
        skill_id
    }

    fn valid_snapshot_fixture(tmp: &Path) -> (CentralStore, PathBuf, String) {
        let store = fixture_store(tmp);
        let skill_dir = fixture_skill_dir(tmp);
        fs::create_dir_all(&skill_dir).unwrap();
        let skill_id = retarget_fixture(&store, &skill_dir);
        create_snapshot(
            &store,
            &skill_dir,
            &skill_id,
            "g000001",
            "v000001",
            &[("SKILL.md", "# alpha\n")],
        );
        write_contract(
            store.root(),
            &skill_id,
            "g000001",
            snapshot_target("v000001"),
        );
        (store, skill_dir, skill_id)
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
        let (store, skill_dir, _) = valid_snapshot_fixture(tmp.path());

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
        write_identity(
            store.root(),
            &skill_id,
            "/somewhere/else",
            "g000001",
            TEST_INSTALLATION_ID,
        );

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
    // installation marker and version evidence
    // ─────────────────────────────────────────────────────────────────────

    #[test]
    fn changed_installation_id_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let (store, skill_dir, _) = valid_snapshot_fixture(tmp.path());
        write_installation(&skill_dir, &"f".repeat(64));

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralContractInvalid { .. }),
            "expected CentralContractInvalid, got {err:?}"
        );
    }

    #[test]
    fn installation_location_mismatch_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let (store, skill_dir, _) = valid_snapshot_fixture(tmp.path());
        write_installation_location(&skill_dir, TEST_INSTALLATION_ID, "dev=1:ino=2");

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralContractInvalid { .. }),
            "expected CentralContractInvalid, got {err:?}"
        );
    }

    #[test]
    fn missing_installation_marker_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let (store, skill_dir, _) = valid_snapshot_fixture(tmp.path());
        fs::remove_file(skill_dir.join(".skill-meta").join(INSTALLATION_JSON)).unwrap();

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralStoreInvalid { .. }),
            "expected CentralStoreInvalid, got {err:?}"
        );
    }

    #[test]
    fn tampered_version_signature_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let (store, skill_dir, skill_id) = valid_snapshot_fixture(tmp.path());
        let path = store
            .root()
            .join(SKILLS_DIR)
            .join(&skill_id)
            .join(GENERATIONS_DIR)
            .join("g000001")
            .join(VERSIONS_DIR)
            .join("v000001.json");
        let mut manifest: serde_json::Value =
            serde_json::from_str(&fs::read_to_string(&path).unwrap()).unwrap();
        manifest["signature"]["value"] = serde_json::json!(STANDARD.encode([0_u8; 64]));
        fs::write(&path, manifest.to_string()).unwrap();

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralContractInvalid { .. }),
            "expected CentralContractInvalid, got {err:?}"
        );
    }

    #[test]
    fn tampered_manifest_content_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let (store, skill_dir, skill_id) = valid_snapshot_fixture(tmp.path());
        let path = store
            .root()
            .join(SKILLS_DIR)
            .join(&skill_id)
            .join(GENERATIONS_DIR)
            .join("g000001")
            .join(VERSIONS_DIR)
            .join("v000001.json");
        let mut manifest: serde_json::Value =
            serde_json::from_str(&fs::read_to_string(&path).unwrap()).unwrap();
        manifest["policy"] = serde_json::json!("block");
        fs::write(&path, manifest.to_string()).unwrap();

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralContractInvalid { .. }),
            "expected CentralContractInvalid, got {err:?}"
        );
    }

    #[test]
    fn tampered_snapshot_content_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let (store, skill_dir, skill_id) = valid_snapshot_fixture(tmp.path());
        let snapshot = snapshot_path(&store, &skill_id, "g000001", "v000001");
        fs::write(snapshot.join("SKILL.md"), "tampered\n").unwrap();

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralContractInvalid { .. }),
            "expected CentralContractInvalid, got {err:?}"
        );
    }

    #[test]
    fn snapshot_without_skill_md_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let store = fixture_store(tmp.path());
        let skill_dir = fixture_skill_dir(tmp.path());
        fs::create_dir_all(&skill_dir).unwrap();
        let skill_id = retarget_fixture(&store, &skill_dir);
        create_snapshot(
            &store,
            &skill_dir,
            &skill_id,
            "g000001",
            "v000001",
            &[("run.sh", "echo hi\n")],
        );
        write_contract(
            store.root(),
            &skill_id,
            "g000001",
            snapshot_target("v000001"),
        );

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralContractInvalid { .. }),
            "expected CentralContractInvalid, got {err:?}"
        );
    }

    #[test]
    fn missing_trust_anchor_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let (store, skill_dir, _) = valid_snapshot_fixture(tmp.path());
        fs::remove_file(store.root().join(TRUST_JSON)).unwrap();

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralStoreInvalid { .. }),
            "expected CentralStoreInvalid, got {err:?}"
        );
    }

    #[test]
    fn missing_version_evidence_is_rejected() {
        let tmp = tempfile::tempdir().unwrap();
        let (store, skill_dir, skill_id) = valid_snapshot_fixture(tmp.path());
        fs::remove_file(
            store
                .root()
                .join(SKILLS_DIR)
                .join(&skill_id)
                .join(GENERATIONS_DIR)
                .join("g000001")
                .join(VERSIONS_DIR)
                .join("v000001.json"),
        )
        .unwrap();

        let err = store.load(&skill_dir).unwrap_err();
        assert!(
            matches!(err, ActivationError::CentralStoreInvalid { .. }),
            "expected CentralStoreInvalid, got {err:?}"
        );
    }

    #[test]
    fn physical_alias_uses_canonical_identity() {
        let tmp = tempfile::tempdir().unwrap();
        let store = fixture_store(tmp.path());
        let physical = tmp.path().join("physical/alpha-instance");
        let canonical = tmp.path().join("canonical/alpha");
        fs::create_dir_all(&physical).unwrap();
        fs::create_dir_all(&canonical).unwrap();
        write_installation(&physical, TEST_INSTALLATION_ID);
        write_trust(store.root());
        let canonical_str = canonical.to_str().unwrap().to_string();
        let skill_id = derive_skill_id(&canonical_str);
        write_identity(
            store.root(),
            &skill_id,
            &canonical_str,
            "g000001",
            TEST_INSTALLATION_ID,
        );
        create_snapshot(
            &store,
            &canonical,
            &skill_id,
            "g000001",
            "v000001",
            &[("SKILL.md", "# alpha\n")],
        );
        write_contract(
            store.root(),
            &skill_id,
            "g000001",
            snapshot_target("v000001"),
        );

        let target = store.load_for(&physical, &canonical).unwrap();
        assert!(matches!(
            target,
            ActiveTarget::Snapshot { ref version, .. } if version == "v000001"
        ));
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
    fn missing_identity_advances_freshness_and_load_rejects() {
        let tmp = tempfile::tempdir().unwrap();
        let (store, skill_dir, skill_id) = valid_snapshot_fixture(tmp.path());
        let baseline = store.freshness(&skill_dir);
        assert!(baseline.json_mtime.is_some());
        assert!(baseline.identity_mtime.is_some());

        std::thread::sleep(std::time::Duration::from_millis(20));
        fs::remove_file(
            store
                .root()
                .join(SKILLS_DIR)
                .join(&skill_id)
                .join(IDENTITY_JSON),
        )
        .unwrap();
        let current = store.freshness(&skill_dir);
        assert!(
            baseline.has_advanced(&current),
            "removing the identity must advance freshness: {baseline:?} -> {current:?}"
        );
        assert!(store.load(&skill_dir).is_err());
    }

    #[test]
    fn corrupt_identity_advances_freshness_and_load_rejects() {
        let tmp = tempfile::tempdir().unwrap();
        let (store, skill_dir, skill_id) = valid_snapshot_fixture(tmp.path());
        let baseline = store.freshness(&skill_dir);

        std::thread::sleep(std::time::Duration::from_millis(20));
        write_file(
            &store
                .root()
                .join(SKILLS_DIR)
                .join(&skill_id)
                .join(IDENTITY_JSON),
            "{not json",
        );
        let current = store.freshness(&skill_dir);
        assert!(
            baseline.has_advanced(&current),
            "corrupting the identity must advance freshness: {baseline:?} -> {current:?}"
        );
        assert!(store.load(&skill_dir).is_err());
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
