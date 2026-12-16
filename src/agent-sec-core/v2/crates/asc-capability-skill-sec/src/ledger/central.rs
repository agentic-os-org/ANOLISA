//! Administrator-enabled central publication of the one verified effective version.
//!
//! Embedded `.skill-meta` stays authoritative; when the daemon configures a central
//! store, every successful activation refresh republishes the selected version into
//! the layout consumed by `SkillFS` and Hermes:
//!
//! ```text
//! store/
//!   skills/<skill-id>/identity.json
//!   skills/<skill-id>/generations/<generation-id>/activation.json
//!   skills/<skill-id>/generations/<generation-id>/snapshots/<version-id>/...
//! ```
//!
//! Durability rules: the generation is complete on disk before `identity.json`
//! points at it, so an interrupted publication leaves the previous generation
//! effective. A retained installation identity keeps rewrites in place; replacing
//! the Skill installation rotates the generation while old generations stay
//! readable. An exclusive store lock serializes publishers across processes.

use super::content::Content;
use super::storage::{Directory, MAX_RECORD_BYTES, missing, nonce};
use crate::{Manifest, SigningIdentity, SkillIdentity, SkillSecError, check_deadline, io_error};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use rustix::fs::{FlockOperation, Mode, OFlags, openat};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::fs::File;
use std::os::unix::fs::{MetadataExt as _, PermissionsExt as _};
use std::path::{Component, Path, PathBuf};
use std::time::{Duration, Instant};

const SKILLS_DIR: &str = "skills";
const GENERATIONS_DIR: &str = "generations";
const SNAPSHOTS_DIR: &str = "snapshots";
const IDENTITY_JSON: &str = "identity.json";
const ACTIVATION_JSON: &str = "activation.json";
const INSTALLATION_JSON: &str = "installation.json";
const VERSIONS_DIR: &str = "versions";
const TRUST_JSON: &str = "trust.json";
const TRUST_SCHEMA: u64 = 1;
const STORE_LOCK: &str = ".lock";
const IDENTITY_SCHEMA: u64 = 2;
const ACTIVATION_SCHEMA: u64 = 2;
const INSTALLATION_SCHEMA: u32 = 1;
const SKILL_ID_DOMAIN: &[u8] = b"agent-sec/skill-ledger/skill-id\0";
const SKILL_ID_LEN: usize = 32;
const MAX_DOCUMENT_BYTES: u64 = 64 * 1024;

/// One daemon-configured central store. Construction validates only the lexical
/// shape; the store tree is created on first publication.
#[derive(Debug, Clone)]
pub struct CentralPublisher {
    root: PathBuf,
}

impl CentralPublisher {
    /// Accepts an absolute, lexically normalized store directory.
    ///
    /// # Errors
    /// Rejects relative, ambiguous or traversal-containing paths.
    pub fn new(store_dir: impl Into<PathBuf>) -> Result<Self, SkillSecError> {
        let root = store_dir.into();
        SkillIdentity::new(&root)?;
        Ok(Self { root })
    }

    /// Configured store root, reported back to callers with each publication.
    pub fn root(&self) -> &Path {
        &self.root
    }

    pub(crate) fn publish(
        &self,
        ledger: &super::Ledger,
        key: &SigningIdentity,
        identity: &SkillIdentity,
        active: Option<&str>,
        deadline: Instant,
    ) -> Result<Value, SkillSecError> {
        self.publish_with(ledger, key, identity, active, deadline, |_| Ok(()))
    }

    fn publish_with(
        &self,
        ledger: &super::Ledger,
        key: &SigningIdentity,
        identity: &SkillIdentity,
        active: Option<&str>,
        deadline: Instant,
        before_identity: impl FnOnce(&Value) -> Result<(), SkillSecError>,
    ) -> Result<Value, SkillSecError> {
        check_deadline(deadline)?;
        // Resolve and verify the effective version before touching the store, so a
        // publication never starts from unauthenticated content.
        let target = match active {
            Some(id) => {
                let manifest = ledger.version(id, key, identity, deadline)?;
                let content = ledger.snapshot(&manifest, deadline)?;
                Some((id.to_owned(), manifest, content))
            }
            None => None,
        };
        create_publication_root(&self.root)?;
        let store = Directory::open(&self.root)?;
        let _lock = exclusive(&store, deadline)?;
        publish_trust(&store, key, deadline)?;
        let skills = store.child(SKILLS_DIR, true)?;
        let skill_id = derive_skill_id(identity);
        let skill = skills.child(&skill_id, true)?;
        let generations = skill.child(GENERATIONS_DIR, true)?;

        let installation = installation(&ledger.meta, deadline)?;
        let existing = read_identity(&skill, &skill_id, identity, deadline)?;
        let registered = existing.is_some();
        let same_installation = existing
            .as_ref()
            .is_some_and(|record| record.installation_id == installation.id);
        let (generation_id, register) = match existing {
            Some(record) if same_installation => {
                match generations.child(&record.generation_id, false) {
                    Ok(_) => (record.generation_id, false),
                    Err(error) if missing(&error) => {
                        (next_generation(&generations, deadline)?, true)
                    }
                    Err(error) => return Err(error),
                }
            }
            // A persisted installation record whose identity was not committed
            // (or a reinstalled Skill) must never reuse the previous owner's
            // generation: retries allocate a fresh generation and leave the
            // previously trusted snapshot bytes untouched.
            _ => (next_generation(&generations, deadline)?, true),
        };
        let generation = generations.child(&generation_id, true)?;
        let mut snapshot_created = false;
        if let Some((version, manifest, content)) = &target {
            let snapshots = generation.child(SNAPSHOTS_DIR, true)?;
            snapshot_created = ensure_snapshot(&snapshots, version, manifest, content, deadline)?;
            let versions = generation.child(VERSIONS_DIR, true)?;
            publish_manifest(&versions, version, manifest, deadline)?;
        }
        let activation_updated = write_activation(
            &generation,
            &skill_id,
            &generation_id,
            target.as_ref().map(|(version, _, _)| version.as_str()),
            deadline,
        )?;
        if register {
            // Identity is written last: readers only switch once the generation
            // it names already carries a complete activation contract.
            let document = json!({
                "schemaVersion":IDENTITY_SCHEMA,
                "skillId":skill_id,
                "canonicalSkillDir":identity.path(),
                "generationId":generation_id,
                "installationId":installation.id,
                "updatedAt":now(),
            });
            before_identity(&document)?;
            skill.write_atomic(IDENTITY_JSON, &serde_json::to_vec(&document)?, true)?;
        }
        Ok(json!({
            "enabled":true,
            "storeDir":self.root,
            "skillId":skill_id,
            "generationId":generation_id,
            "target":target.as_ref().map(|(version, _, _)| version.as_str()),
            "rotated":register && registered,
            "registered":register,
            "snapshotCreated":snapshot_created,
            "activationUpdated":activation_updated,
        }))
    }
}

struct Installation {
    id: String,
}

struct RegisteredIdentity {
    generation_id: String,
    installation_id: String,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct InstallationRecord {
    schema_version: u32,
    installation_id: String,
    location: String,
    created_at: String,
}

/// Reads or creates the identity that binds one physical Skill installation to
/// its central generation. A replaced installation (missing record or changed
/// `.skill-meta` device/inode) yields a fresh identity and rotates generations.
fn installation(meta: &Directory, deadline: Instant) -> Result<Installation, SkillSecError> {
    check_deadline(deadline)?;
    let stat = rustix::fs::fstat(&meta.file).map_err(|e| io_error(&meta.path, e))?;
    let location = format!("dev={}:ino={}", stat.st_dev, stat.st_ino);
    let existing = match meta.read(INSTALLATION_JSON, MAX_DOCUMENT_BYTES, deadline) {
        Ok(bytes) => serde_json::from_slice::<InstallationRecord>(&bytes)
            .ok()
            .filter(|record| {
                record.schema_version == INSTALLATION_SCHEMA
                    && record.location == location
                    && record.installation_id.len() == 64
                    && record
                        .installation_id
                        .bytes()
                        .all(|c| c.is_ascii_hexdigit())
            })
            .map(|record| record.installation_id),
        Err(error) if missing(&error) => None,
        Err(error) => return Err(error),
    };
    if let Some(id) = existing {
        return Ok(Installation { id });
    }
    let id = nonce("")?;
    let record = InstallationRecord {
        schema_version: INSTALLATION_SCHEMA,
        installation_id: id.clone(),
        location,
        created_at: now(),
    };
    meta.write_atomic(INSTALLATION_JSON, &serde_json::to_vec(&record)?, true)?;
    Ok(Installation { id })
}

fn read_identity(
    skill: &Directory,
    skill_id: &str,
    identity: &SkillIdentity,
    deadline: Instant,
) -> Result<Option<RegisteredIdentity>, SkillSecError> {
    let bytes = match skill.read(IDENTITY_JSON, MAX_DOCUMENT_BYTES, deadline) {
        Ok(bytes) => bytes,
        Err(error) if missing(&error) => return Ok(None),
        Err(error) => return Err(error),
    };
    let value: Value = serde_json::from_slice(&bytes)
        .map_err(|_| SkillSecError::Integrity("central identity is not valid JSON".into()))?;
    let map = value
        .as_object()
        .ok_or_else(|| SkillSecError::Integrity("central identity is not an object".into()))?;
    if map.get("schemaVersion").and_then(Value::as_u64) != Some(IDENTITY_SCHEMA) {
        return Err(SkillSecError::Integrity(
            "central identity schema is not 2".into(),
        ));
    }
    let field = |name: &str| {
        map.get(name).and_then(Value::as_str).ok_or_else(|| {
            SkillSecError::Integrity(format!("central identity field '{name}' is missing"))
        })
    };
    if field("skillId")? != skill_id {
        return Err(SkillSecError::Integrity(
            "central identity skillId does not match the derived id".into(),
        ));
    }
    if field("canonicalSkillDir")? != identity.path().to_string_lossy().as_ref() {
        return Err(SkillSecError::Integrity(
            "central identity canonicalSkillDir does not match the Skill".into(),
        ));
    }
    let generation = field("generationId")?;
    if !generation_id(generation) {
        return Err(SkillSecError::Integrity(
            "central identity generationId is not canonical".into(),
        ));
    }
    let installation = field("installationId")?;
    if installation.len() != 64 || !installation.bytes().all(|c| c.is_ascii_hexdigit()) {
        return Err(SkillSecError::Integrity(
            "central identity installationId is not canonical".into(),
        ));
    }
    Ok(Some(RegisteredIdentity {
        generation_id: generation.to_owned(),
        installation_id: installation.to_owned(),
    }))
}

fn publish_trust(
    store: &Directory,
    key: &SigningIdentity,
    deadline: Instant,
) -> Result<(), SkillSecError> {
    check_deadline(deadline)?;
    let public_key = STANDARD.encode(key.public_key());
    let document = json!({
        "schemaVersion": TRUST_SCHEMA,
        "algorithm": "ed25519",
        "publicKey": public_key,
        "keyFingerprint": key.fingerprint(),
    });
    let bytes = serde_json::to_vec(&document)?;
    match store.read(TRUST_JSON, MAX_DOCUMENT_BYTES, deadline) {
        Ok(existing) if existing == bytes => return Ok(()),
        Ok(existing) => {
            let parsed: Value = serde_json::from_slice(&existing).map_err(|_| {
                SkillSecError::Integrity("central trust document is not valid JSON".into())
            })?;
            if parsed.get("keyFingerprint").and_then(Value::as_str)
                != Some(key.fingerprint().as_str())
            {
                return Err(SkillSecError::Integrity(
                    "central store trust anchor belongs to a different signing key".into(),
                ));
            }
        }
        Err(error) if missing(&error) => {}
        Err(error) => return Err(error),
    }
    store.write_atomic(TRUST_JSON, &bytes, true)?;
    Ok(())
}

fn publish_manifest(
    versions: &Directory,
    version: &str,
    manifest: &Manifest,
    deadline: Instant,
) -> Result<(), SkillSecError> {
    check_deadline(deadline)?;
    let name = format!("{version}.json");
    let bytes = serde_json::to_vec(manifest)?;
    match versions.read(&name, MAX_RECORD_BYTES, deadline) {
        Ok(existing) if existing == bytes => return Ok(()),
        Ok(_) => {
            return Err(SkillSecError::Integrity(
                "published version evidence already exists with different bytes".into(),
            ));
        }
        Err(error) if missing(&error) => {}
        Err(error) => return Err(error),
    }
    versions.write_atomic(&name, &bytes, false)?;
    Ok(())
}

/// Creates the publication root and missing namespace parents with an explicit
/// reader-searchable mode. Existing ancestors are never relaxed; the private
/// signing state lives outside this tree and keeps its own permissions.
fn create_publication_root(root: &Path) -> Result<(), SkillSecError> {
    let mut current = PathBuf::from("/");
    for component in root.components() {
        match component {
            Component::RootDir => continue,
            Component::Normal(part) => current.push(part),
            Component::CurDir | Component::ParentDir | Component::Prefix(_) => {
                return Err(SkillSecError::Invalid(
                    "central store root must be lexically normalized".into(),
                ));
            }
        }
        let mut created = false;
        match std::fs::symlink_metadata(&current) {
            Ok(_) => {}
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                match std::fs::create_dir(&current) {
                    Ok(()) => created = true,
                    Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => {}
                    Err(error) => return Err(io_error(&current, error)),
                }
            }
            Err(error) => return Err(io_error(&current, error)),
        }
        let meta = std::fs::symlink_metadata(&current).map_err(|e| io_error(&current, e))?;
        if !meta.file_type().is_dir() || meta.file_type().is_symlink() {
            return Err(SkillSecError::Integrity(format!(
                "central publication path is not a plain directory: {}",
                current.display()
            )));
        }
        if created {
            std::fs::set_permissions(&current, std::fs::Permissions::from_mode(0o755))
                .map_err(|e| io_error(&current, e))?;
        } else if current == root {
            let mode = meta.permissions().mode() & 0o777;
            if mode & 0o005 != 0o005 {
                std::fs::set_permissions(&current, std::fs::Permissions::from_mode(mode | 0o055))
                    .map_err(|e| io_error(&current, e))?;
            }
        }
    }
    let meta = std::fs::symlink_metadata(root).map_err(|e| io_error(root, e))?;
    if meta.uid() != 0 && meta.uid() != rustix::process::geteuid().as_raw() {
        return Err(SkillSecError::Integrity(
            "central store root is owned by another user".into(),
        ));
    }
    Ok(())
}

fn ensure_snapshot(
    snapshots: &Directory,
    version: &str,
    manifest: &Manifest,
    content: &Content,
    deadline: Instant,
) -> Result<bool, SkillSecError> {
    check_deadline(deadline)?;
    match snapshots.child(version, false) {
        Ok(existing) => {
            if Content::capture(&existing, true, deadline)
                .map(|captured| captured.hashes() == manifest.file_hashes)
                .unwrap_or(false)
            {
                return Ok(false);
            }
            // A stale or partial snapshot from an interrupted earlier publication
            // is never referenced by activation; replace it under the store lock.
            snapshots.remove_child(version, deadline)?;
        }
        Err(error) if missing(&error) => {}
        Err(_) => {
            // A file or link occupies the version name; remove the entry itself.
            snapshots.remove_child(version, deadline)?;
        }
    }
    let temporary = nonce(".snapshot-")?;
    let staging = snapshots.fresh_child(&temporary)?;
    let result = (|| {
        content.write(&staging, deadline)?;
        if Content::capture(&staging, true, deadline)?.hashes() != manifest.file_hashes {
            return Err(SkillSecError::Integrity(
                "central snapshot changed before publication".into(),
            ));
        }
        snapshots.rename_child(&temporary, version)
    })();
    if result.is_err() {
        let _ = snapshots.remove_child(&temporary, Instant::now() + Duration::from_secs(5));
    }
    result.map(|()| true)
}

fn write_activation(
    generation: &Directory,
    skill_id: &str,
    generation_id: &str,
    target: Option<&str>,
    deadline: Instant,
) -> Result<bool, SkillSecError> {
    check_deadline(deadline)?;
    let bytes = serde_json::to_vec(&json!({
        "schemaVersion":ACTIVATION_SCHEMA,
        "skillId":skill_id,
        "generationId":generation_id,
        "target":target.map(|version| json!({"kind":"snapshot","versionId":version})),
    }))?;
    match generation.read(ACTIVATION_JSON, MAX_DOCUMENT_BYTES, deadline) {
        Ok(existing) if existing == bytes => return Ok(false),
        Ok(_) => {}
        Err(error) if missing(&error) => {}
        Err(error) => return Err(error),
    }
    generation.write_atomic(ACTIVATION_JSON, &bytes, true)?;
    Ok(true)
}

fn next_generation(generations: &Directory, deadline: Instant) -> Result<String, SkillSecError> {
    let mut highest = 0_u32;
    for name in generations.names(deadline)? {
        check_deadline(deadline)?;
        if let Some(number) = name
            .strip_prefix('g')
            .filter(|digits| digits.len() == 6)
            .and_then(|digits| digits.parse::<u32>().ok())
        {
            highest = highest.max(number);
        }
    }
    let number = highest
        .checked_add(1)
        .filter(|number| *number <= 999_999)
        .ok_or_else(|| SkillSecError::Invalid("central generation space exhausted".into()))?;
    Ok(format!("g{number:06}"))
}

fn generation_id(value: &str) -> bool {
    value
        .strip_prefix('g')
        .is_some_and(|digits| digits.len() == 6 && digits.bytes().all(|c| c.is_ascii_digit()))
}

fn derive_skill_id(identity: &SkillIdentity) -> String {
    let path = identity.path().to_string_lossy();
    let mut input = Vec::with_capacity(SKILL_ID_DOMAIN.len() + path.len());
    input.extend_from_slice(SKILL_ID_DOMAIN);
    input.extend_from_slice(path.as_bytes());
    let digest = crate::integrity::digest(&input);
    let hex = digest.strip_prefix("sha256:").unwrap_or_default();
    hex.get(..SKILL_ID_LEN).unwrap_or(hex).to_owned()
}

fn exclusive(store: &Directory, deadline: Instant) -> Result<File, SkillSecError> {
    let path = store.path.join(STORE_LOCK);
    let mut file = None;
    // Darwin's APFS reports a spurious ENOENT when two threads create the same
    // name at once, so a concurrent publisher retries the exclusive create.
    for attempt in 0..10 {
        check_deadline(deadline)?;
        match openat(
            &store.file,
            STORE_LOCK,
            OFlags::RDWR | OFlags::CREATE | OFlags::CLOEXEC | OFlags::NOFOLLOW,
            Mode::from_raw_mode(0o644),
        ) {
            Ok(fd) => {
                file = Some(File::from(fd));
                break;
            }
            Err(rustix::io::Errno::NOENT) if attempt < 9 => {
                std::thread::sleep(Duration::from_millis(1));
            }
            Err(error) => return Err(io_error(&path, error)),
        }
    }
    let file =
        file.ok_or_else(|| io_error(&path, std::io::Error::from(std::io::ErrorKind::NotFound)))?;
    loop {
        check_deadline(deadline)?;
        match rustix::fs::flock(&file, FlockOperation::NonBlockingLockExclusive) {
            Ok(()) => return Ok(file),
            Err(rustix::io::Errno::WOULDBLOCK) => {
                std::thread::sleep(Duration::from_millis(5));
            }
            Err(error) => return Err(io_error(&path, error)),
        }
    }
}

fn now() -> String {
    chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Micros, true)
}

#[cfg(test)]
mod tests {
    use super::super::Ledger;
    use super::*;
    use crate::scanner::ScannerRegistry;
    use crate::service::tests::{deadline, fixture};
    use crate::{KeyStore, SkillSecService};
    use std::fs;

    fn store(root: &crate::SkillRoot) -> PathBuf {
        root.io_dir.parent().unwrap().join("central-store")
    }

    fn read_json(path: &Path) -> Value {
        serde_json::from_slice(&fs::read(path).unwrap()).unwrap()
    }

    fn fixture_ledger(
        service: &crate::SkillSecService,
        root: &crate::SkillRoot,
    ) -> (Ledger, SigningIdentity) {
        let directory = Directory::open(&root.io_dir).unwrap();
        let ledger = Ledger::open(&directory, false).unwrap().unwrap();
        let key = KeyStore::open(&service.config().unwrap().state_dir)
            .unwrap()
            .load()
            .unwrap();
        (ledger, key)
    }

    fn certified() -> (
        tempfile::TempDir,
        std::sync::Arc<SkillSecService>,
        crate::SkillRoot,
        Ledger,
        SigningIdentity,
    ) {
        let (temporary, service, root) = fixture();
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap();
        let (ledger, key) = fixture_ledger(&service, &root);
        (temporary, service, root, ledger, key)
    }

    #[test]
    fn publishes_the_effective_version_in_the_shared_layout() {
        let (_temporary, _service, root, ledger, key) = certified();
        let publisher = CentralPublisher::new(store(&root)).unwrap();
        let result = publisher
            .publish(&ledger, &key, &root.identity, Some("v000001"), deadline())
            .unwrap();
        assert_eq!(result["target"], "v000001");
        assert_eq!(result["generationId"], "g000001");
        assert_eq!(result["registered"], true);
        assert_eq!(result["rotated"], false);
        assert_eq!(result["snapshotCreated"], true);
        assert_eq!(result["activationUpdated"], true);

        let skill_id = result["skillId"].as_str().unwrap();
        assert_eq!(skill_id.len(), 32);
        assert_eq!(derive_skill_id(&root.identity), skill_id);
        let skill_root = store(&root).join(SKILLS_DIR).join(skill_id);
        let identity = read_json(&skill_root.join(IDENTITY_JSON));
        assert_eq!(identity["schemaVersion"], 2);
        assert_eq!(identity["skillId"], skill_id);
        assert_eq!(identity["canonicalSkillDir"], json!(root.identity.path()));
        assert_eq!(identity["generationId"], "g000001");

        let generation = skill_root.join(GENERATIONS_DIR).join("g000001");
        assert!(
            fs::symlink_metadata(&generation).unwrap().is_dir(),
            "consumers reject symlinked generations"
        );
        let activation = read_json(&generation.join(ACTIVATION_JSON));
        assert_eq!(activation["schemaVersion"], 2);
        assert_eq!(activation["skillId"], skill_id);
        assert_eq!(activation["generationId"], "g000001");
        assert_eq!(
            activation["target"],
            json!({"kind":"snapshot","versionId":"v000001"})
        );
        let snapshot = generation.join(SNAPSHOTS_DIR).join("v000001");
        assert_eq!(
            fs::read(snapshot.join("SKILL.md")).unwrap(),
            fs::read(root.io_dir.join("SKILL.md")).unwrap()
        );
        let trust = read_json(&store(&root).join(TRUST_JSON));
        assert_eq!(trust["algorithm"], "ed25519");
        assert_eq!(trust["keyFingerprint"], key.fingerprint());
        let manifest = read_json(&generation.join(VERSIONS_DIR).join("v000001.json"));
        assert_eq!(manifest["versionId"], "v000001");
        assert_eq!(manifest["signature"]["keyFingerprint"], key.fingerprint());
        assert_eq!(
            fs::read(snapshot.join("run.sh")).unwrap(),
            fs::read(root.io_dir.join("run.sh")).unwrap()
        );
    }

    #[test]
    fn republishing_an_unchanged_selection_writes_nothing() {
        let (_temporary, _service, root, ledger, key) = certified();
        let publisher = CentralPublisher::new(store(&root)).unwrap();
        let first = publisher
            .publish(&ledger, &key, &root.identity, Some("v000001"), deadline())
            .unwrap();
        let skill_root = store(&root)
            .join(SKILLS_DIR)
            .join(first["skillId"].as_str().unwrap());
        let identity_path = skill_root.join(IDENTITY_JSON);
        let activation_path = skill_root
            .join(GENERATIONS_DIR)
            .join("g000001")
            .join(ACTIVATION_JSON);
        let identity_before = fs::read(&identity_path).unwrap();
        let activation_before = fs::read(&activation_path).unwrap();

        let second = publisher
            .publish(&ledger, &key, &root.identity, Some("v000001"), deadline())
            .unwrap();
        assert_eq!(second["registered"], false);
        assert_eq!(second["snapshotCreated"], false);
        assert_eq!(second["activationUpdated"], false);
        assert_eq!(fs::read(&identity_path).unwrap(), identity_before);
        assert_eq!(fs::read(&activation_path).unwrap(), activation_before);
        assert_eq!(
            fs::read_dir(skill_root.join(GENERATIONS_DIR))
                .unwrap()
                .count(),
            1
        );
    }

    #[test]
    fn reinstalling_rotates_the_generation_and_keeps_history() {
        let (_temporary, _service, root, ledger, key) = certified();
        let publisher = CentralPublisher::new(store(&root)).unwrap();
        let first = publisher
            .publish(&ledger, &key, &root.identity, Some("v000001"), deadline())
            .unwrap();
        let skill_root = store(&root)
            .join(SKILLS_DIR)
            .join(first["skillId"].as_str().unwrap());
        fs::remove_file(root.io_dir.join(".skill-meta").join(INSTALLATION_JSON)).unwrap();

        let second = publisher
            .publish(&ledger, &key, &root.identity, Some("v000001"), deadline())
            .unwrap();
        assert_eq!(second["generationId"], "g000002");
        assert_eq!(second["rotated"], true);
        assert_eq!(
            read_json(&skill_root.join(IDENTITY_JSON))["generationId"],
            "g000002"
        );
        // The previous generation keeps its complete contract for older readers.
        let previous = skill_root.join(GENERATIONS_DIR).join("g000001");
        assert_eq!(
            read_json(&previous.join(ACTIVATION_JSON))["target"],
            json!({"kind":"snapshot","versionId":"v000001"})
        );
        assert!(
            previous
                .join(SNAPSHOTS_DIR)
                .join("v000001")
                .join("SKILL.md")
                .exists()
        );
    }

    #[test]
    fn interrupted_registration_keeps_the_previous_generation_effective() {
        let (_temporary, service, root, ledger, key) = certified();
        let publisher = CentralPublisher::new(store(&root)).unwrap();
        let first = publisher
            .publish(&ledger, &key, &root.identity, Some("v000001"), deadline())
            .unwrap();
        let skill_root = store(&root)
            .join(SKILLS_DIR)
            .join(first["skillId"].as_str().unwrap());
        let identity_path = skill_root.join(IDENTITY_JSON);
        let identity_before = fs::read(&identity_path).unwrap();
        fs::remove_file(root.io_dir.join(".skill-meta").join(INSTALLATION_JSON)).unwrap();

        let failure = publisher
            .publish_with(
                &ledger,
                &key,
                &root.identity,
                Some("v000001"),
                deadline(),
                |_| Err(SkillSecError::Integrity("injected identity failure".into())),
            )
            .unwrap_err();
        assert!(matches!(failure, SkillSecError::Integrity(_)));
        assert_eq!(fs::read(&identity_path).unwrap(), identity_before);
        assert_eq!(
            read_json(&skill_root.join(IDENTITY_JSON))["generationId"],
            "g000001"
        );
        assert_eq!(
            read_json(
                &skill_root
                    .join(GENERATIONS_DIR)
                    .join("g000001")
                    .join(ACTIVATION_JSON)
            )["target"],
            json!({"kind":"snapshot","versionId":"v000001"})
        );

        // A different-content reinstall interrupted before identity commit must
        // never reuse or overwrite the previous installation's generation.
        let previous_snapshot = skill_root
            .join(GENERATIONS_DIR)
            .join("g000001")
            .join(SNAPSHOTS_DIR)
            .join("v000001")
            .join("SKILL.md");
        let previous_bytes = fs::read(&previous_snapshot).unwrap();
        let previous_contract = fs::read(
            skill_root
                .join(GENERATIONS_DIR)
                .join("g000001")
                .join(ACTIVATION_JSON),
        )
        .unwrap();
        fs::write(root.io_dir.join("SKILL.md"), b"reinstalled content\n").unwrap();
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap();
        fs::remove_file(root.io_dir.join(".skill-meta").join(INSTALLATION_JSON)).unwrap();
        let second_failure = publisher
            .publish_with(
                &ledger,
                &key,
                &root.identity,
                Some("v000002"),
                deadline(),
                |_| Err(SkillSecError::Integrity("injected identity failure".into())),
            )
            .unwrap_err();
        assert!(matches!(second_failure, SkillSecError::Integrity(_)));
        let completed = publisher
            .publish(&ledger, &key, &root.identity, Some("v000002"), deadline())
            .unwrap();
        assert_eq!(completed["registered"], true);
        assert_eq!(completed["rotated"], true);
        assert_ne!(completed["generationId"], "g000001");
        let identity = read_json(&skill_root.join(IDENTITY_JSON));
        let effective = skill_root
            .join(GENERATIONS_DIR)
            .join(identity["generationId"].as_str().unwrap());
        assert_eq!(
            read_json(&effective.join(ACTIVATION_JSON))["target"],
            json!({"kind":"snapshot","versionId":"v000002"})
        );
        assert_eq!(
            fs::read(
                effective
                    .join(SNAPSHOTS_DIR)
                    .join("v000002")
                    .join("SKILL.md")
            )
            .unwrap(),
            b"reinstalled content\n"
        );
        assert_eq!(fs::read(&previous_snapshot).unwrap(), previous_bytes);
        assert_eq!(
            fs::read(
                skill_root
                    .join(GENERATIONS_DIR)
                    .join("g000001")
                    .join(ACTIVATION_JSON)
            )
            .unwrap(),
            previous_contract
        );
    }

    #[test]
    fn absence_of_a_trusted_version_publishes_a_hidden_contract() {
        let (_temporary, _service, root, ledger, key) = certified();
        let publisher = CentralPublisher::new(store(&root)).unwrap();
        let result = publisher
            .publish(&ledger, &key, &root.identity, None, deadline())
            .unwrap();
        assert!(result["target"].is_null());
        let skill_root = store(&root)
            .join(SKILLS_DIR)
            .join(result["skillId"].as_str().unwrap());
        assert_eq!(
            read_json(
                &skill_root
                    .join(GENERATIONS_DIR)
                    .join(result["generationId"].as_str().unwrap())
                    .join(ACTIVATION_JSON)
            )["target"],
            Value::Null
        );
    }

    #[test]
    fn concurrent_publishers_leave_one_consistent_contract() {
        let (_temporary, _service, root, ledger, key) = certified();
        let store_dir = store(&root);
        std::thread::scope(|scope| {
            for _ in 0..8 {
                let store_dir = store_dir.clone();
                let ledger = &ledger;
                let key = &key;
                let root = &root;
                scope.spawn(move || {
                    let publisher = CentralPublisher::new(store_dir).unwrap();
                    for _ in 0..25 {
                        publisher
                            .publish(ledger, key, &root.identity, Some("v000001"), deadline())
                            .unwrap();
                    }
                });
            }
        });
        let skill = fs::read_dir(store_dir.join(SKILLS_DIR))
            .unwrap()
            .next()
            .unwrap()
            .unwrap()
            .path();
        let identity = read_json(&skill.join(IDENTITY_JSON));
        let generation = skill
            .join(GENERATIONS_DIR)
            .join(identity["generationId"].as_str().unwrap());
        let activation = read_json(&generation.join(ACTIVATION_JSON));
        assert_eq!(activation["generationId"], identity["generationId"]);
        assert_eq!(
            activation["target"],
            json!({"kind":"snapshot","versionId":"v000001"})
        );
        assert_eq!(
            fs::read(
                generation
                    .join(SNAPSHOTS_DIR)
                    .join("v000001")
                    .join("SKILL.md")
            )
            .unwrap(),
            fs::read(root.io_dir.join("SKILL.md")).unwrap()
        );
    }

    #[test]
    fn central_failure_never_replaces_the_embedded_activation() {
        let (_temporary, service, root) = fixture();
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap();
        let config = service.config().unwrap();
        let blocker = root.io_dir.parent().unwrap().join("blocked-store");
        fs::write(&blocker, b"not a directory").unwrap();
        let service = SkillSecService::new(config, ScannerRegistry::default())
            .unwrap()
            .with_central_store(CentralPublisher::new(&blocker).unwrap());
        let activated = service.activate(&root, deadline()).unwrap();
        assert_eq!(activated["activationPending"], true);
        assert_eq!(activated["contractWritten"], false);
        assert_eq!(activated["activationXattr"]["written"], true);
        assert_eq!(activated["central"]["published"], false);
        assert_eq!(activated["central"]["activationPending"], true);
        assert!(
            activated["central"]["error"].is_string(),
            "central failure must be reported beside the embedded result"
        );
    }

    #[test]
    fn configured_central_store_receives_the_active_version() {
        let (_temporary, service, root) = fixture();
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap();
        let latest = fs::read(root.io_dir.join(".skill-meta").join("latest.json")).unwrap();
        let config = service.config().unwrap();
        let central = SkillSecService::new(config, ScannerRegistry::default())
            .unwrap()
            .with_central_store(CentralPublisher::new(store(&root)).unwrap());
        let activated = central.activate(&root, deadline()).unwrap();
        assert_eq!(activated["central"]["target"], "v000001");
        // The embedded Ledger stays authoritative and byte-identical.
        assert_eq!(
            fs::read(root.io_dir.join(".skill-meta").join("latest.json")).unwrap(),
            latest
        );
        // Disabling central publication leaves the embedded workflow intact.
        let embedded =
            SkillSecService::new(central.config().unwrap(), ScannerRegistry::default()).unwrap();
        assert!(embedded.activate(&root, deadline()).unwrap()["central"].is_null());
    }
}
