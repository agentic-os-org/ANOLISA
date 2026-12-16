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
        self.load_with_identity(skill_dir, skill_dir)
    }

    /// Read activation using a separate canonical identity path.
    pub fn load_with_identity(
        &self,
        physical_skill_dir: &Path,
        canonical_skill_dir: &Path,
    ) -> Result<ActiveTarget, ActivationError> {
        match self {
            Self::File => load_activation_prefer_xattr(physical_skill_dir),
            Self::Central(store) => store.load_for(physical_skill_dir, canonical_skill_dir),
        }
    }

    /// Freshness token for the artifact this source consumes.
    pub fn freshness(&self, skill_dir: &Path) -> ActivationFreshness {
        self.freshness_with_identity(skill_dir, skill_dir)
    }

    pub fn freshness_with_identity(
        &self,
        physical_skill_dir: &Path,
        canonical_skill_dir: &Path,
    ) -> ActivationFreshness {
        match self {
            Self::File => ActivationFreshness::snapshot(physical_skill_dir),
            Self::Central(store) => store.freshness_for(physical_skill_dir, canonical_skill_dir),
        }
    }

    /// Trusted central store root when this mount consumes the central store.
    pub fn central_store_root(&self) -> Option<&Path> {
        match self {
            Self::File => None,
            Self::Central(store) => Some(store.root()),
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
    bootstrap_activation_with_roots(source_root, source_root, skill_names, resolver, source)
}

/// Bootstrap with separate physical and canonical identity roots so central
/// lookup ids match writer-derived ids even behind a backing alias.
pub fn bootstrap_activation_with_roots(
    source_root: &Path,
    identity_root: &Path,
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
        let identity_dir = resolver.skill_dir_under(identity_root, name);
        let outcome = source.load_with_identity(&skill_dir, &identity_dir);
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
        use super::super::central::fixtures::{
            TEST_INSTALLATION_ID, create_snapshot, snapshot_target, write_contract, write_identity,
            write_installation, write_trust,
        };
        let store = CentralStore::new(tmp.join("store"));
        let canonical = super::super::central::canonical_skill_path(skill_dir).unwrap();
        let canonical_str = canonical.to_str().unwrap().to_string();
        let skill_id = python_skill_id(&canonical_str);
        write_installation(skill_dir, TEST_INSTALLATION_ID);
        write_trust(store.root());
        write_identity(
            store.root(),
            &skill_id,
            &canonical_str,
            "g000001",
            TEST_INSTALLATION_ID,
        );
        create_snapshot(
            &store,
            skill_dir,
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
