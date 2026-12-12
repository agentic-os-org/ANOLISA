//! B1: Activation contract source selection.
//!
//! SkillFS consumes the activation contract from exactly one place per
//! run: the embedded per-skill `.skill-meta/activation.json` (schema 1,
//! file mode) or the central store generation (schema 2, central mode).
//! [`ActivationSource`] keeps bootstrap, reload, and the convergence
//! watcher on the same contract source so a mount can never mix them.

use std::path::Path;
use std::sync::Arc;

use super::activation::{ActivationError, bootstrap_activation, load_activation_prefer_xattr};
use super::activation_reload::ActivationFreshness;
use super::active::ActiveSkillResolver;
use super::active::ActiveTarget;
use super::central::CentralStore;

/// Which activation contract this mount consumes.
#[derive(Clone, Default)]
pub enum ActivationSource {
    /// Embedded schema-1 `.skill-meta/activation.json` per skill.
    #[default]
    File,
    /// Central schema-2 store contract resolved beneath the trusted root.
    Central(Arc<CentralStore>),
}

impl ActivationSource {
    /// Read the activation state for one physical skill directory.
    pub fn load(&self, skill_dir: &Path) -> Result<ActiveTarget, ActivationError> {
        match self {
            Self::File => load_activation_prefer_xattr(skill_dir),
            Self::Central(store) => store.load(skill_dir),
        }
    }

    /// Freshness token for the artifact this source consumes.
    pub fn freshness(&self, skill_dir: &Path) -> ActivationFreshness {
        match self {
            Self::File => ActivationFreshness::snapshot(skill_dir),
            Self::Central(store) => store.freshness(skill_dir),
        }
    }

    /// Human-readable label for startup diagnostics.
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::File => "file",
            Self::Central(_) => "central",
        }
    }
}

/// Bootstrap the resolver for `skill_names` from `source`.
///
/// Errors are non-fatal per skill: a failing skill is installed as hidden
/// and its error returned for logging.
pub fn bootstrap_activation_with_source(
    source_root: &Path,
    skill_names: &[String],
    resolver: &ActiveSkillResolver,
    source: &ActivationSource,
) -> Vec<(String, Result<ActiveTarget, ActivationError>)> {
    if matches!(source, ActivationSource::File) {
        return bootstrap_activation(source_root, skill_names, resolver);
    }
    let mut results = Vec::with_capacity(skill_names.len());
    for name in skill_names {
        let skill_dir = source_root.join(name);
        let outcome = source.load(&skill_dir);
        let target = match &outcome {
            Ok(target) => target.clone(),
            Err(e) => super::activation::fail_safe_hidden(e),
        };
        resolver.set(name.clone(), target);
        results.push((name.clone(), outcome));
    }
    results
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::path::PathBuf;

    const ID_DOMAIN: &[u8] = b"agent-sec/skill-ledger/skill-id\0";

    fn python_skill_id(canonical: &str) -> String {
        use sha2::{Digest, Sha256};
        let mut hasher = Sha256::new();
        hasher.update(ID_DOMAIN);
        hasher.update(canonical.as_bytes());
        let digest = hasher.finalize();
        let mut hex = String::new();
        for byte in digest {
            hex.push_str(&format!("{byte:02x}"));
        }
        hex.truncate(32);
        hex
    }

    fn write_file(path: &Path, contents: &str) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, contents).unwrap();
    }

    fn central_store_with_snapshot(tmp: &Path, skill_dir: &Path) -> CentralStore {
        let store = CentralStore::new(tmp.join("store"));
        let canonical = super::super::central::canonical_skill_path(skill_dir).unwrap();
        let canonical_str = canonical.to_str().unwrap().to_string();
        let skill_id = python_skill_id(&canonical_str);
        write_file(
            &store
                .root()
                .join("skills")
                .join(&skill_id)
                .join("identity.json"),
            &serde_json::json!({
                "schemaVersion": 2,
                "skillId": skill_id,
                "canonicalSkillDir": canonical_str,
                "generationId": "g000001",
                "installationMarker": "dev=1:ino=2",
            })
            .to_string(),
        );
        let generation = store
            .root()
            .join("skills")
            .join(&skill_id)
            .join("generations")
            .join("g000001");
        fs::create_dir_all(generation.join("snapshots/v000001")).unwrap();
        write_file(
            &generation.join("activation.json"),
            &serde_json::json!({
                "schemaVersion": 2,
                "skillId": skill_id,
                "generationId": "g000001",
                "target": {"kind": "snapshot", "versionId": "v000001"},
            })
            .to_string(),
        );
        store
    }

    #[test]
    fn central_source_loads_snapshot() {
        let tmp = tempfile::tempdir().unwrap();
        let skill_dir: PathBuf = tmp.path().join("alpha");
        fs::create_dir_all(&skill_dir).unwrap();
        let store = central_store_with_snapshot(tmp.path(), &skill_dir);
        let source = ActivationSource::Central(Arc::new(store));

        let target = source.load(&skill_dir).unwrap();
        assert!(matches!(
            target,
            ActiveTarget::Snapshot { ref version, .. } if version == "v000001"
        ));
    }

    #[test]
    fn central_bootstrap_hides_unregistered_skill() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("skills-root");
        let alpha = root.join("alpha");
        fs::create_dir_all(&alpha).unwrap();
        let store = CentralStore::new(tmp.path().join("store"));
        let source = ActivationSource::Central(Arc::new(store));
        let resolver = ActiveSkillResolver::new(&root);

        let names = vec!["alpha".to_string()];
        let results = bootstrap_activation_with_source(&root, &names, &resolver, &source);
        assert!(results[0].1.is_err());
        assert!(matches!(
            resolver.get("alpha"),
            Some(ActiveTarget::Hidden { .. })
        ));
    }

    #[test]
    fn file_source_bootstrap_delegates_to_embedded_loader() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("skills-root");
        let alpha = root.join("alpha");
        fs::create_dir_all(alpha.join(".skill-meta/versions/v000001.snapshot")).unwrap();
        write_file(
            &alpha.join(".skill-meta/activation.json"),
            r#"{"schemaVersion":1,"target":".skill-meta/versions/v000001.snapshot"}"#,
        );
        let resolver = ActiveSkillResolver::new(&root);

        let names = vec!["alpha".to_string()];
        let results =
            bootstrap_activation_with_source(&root, &names, &resolver, &ActivationSource::File);
        assert!(results[0].1.is_ok());
        assert!(matches!(
            resolver.get("alpha"),
            Some(ActiveTarget::Snapshot { .. })
        ));
    }
}
