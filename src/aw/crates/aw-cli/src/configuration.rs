//! Load legacy configurations or expand a short policy at the deployment boundary.

use aw_config::{Deployment, ShortPolicy};
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

/// Configuration bytes plus provenance when a short policy was expanded.
pub struct Loaded {
    /// Original v1alpha1 bytes or deterministic expanded JSON bytes.
    pub bytes: Vec<u8>,
    /// SHA-256 of the user-owned short-policy bytes.
    pub source_sha256: Option<String>,
    /// SHA-256 of the applied Adapter catalog and target mappings.
    pub mapping_sha256: Option<String>,
    /// Selected Provider versions by enabled capability.
    pub provider_versions: BTreeMap<String, String>,
}

/// Return the conventional generated binding next to a short policy.
pub fn default_binding(config: &Path) -> PathBuf {
    config.with_extension("deployment.json")
}

/// Load one execution configuration without changing legacy raw-byte semantics.
///
/// Short policies expand once through the Adapter catalog. Their binding contains
/// target argv and Provider locations; neither is rediscovered during tool calls.
pub fn load(config: &Path, binding: Option<&Path>) -> crate::cli::Result<Loaded> {
    let bytes = crate::cli::read_file(config, aw_config::MAX_DOCUMENT_BYTES)?;
    from_bytes(config, bytes, binding)
}

/// Expand bytes already read through a command's existing secure file boundary.
pub fn from_bytes(
    config: &Path,
    bytes: Vec<u8>,
    binding: Option<&Path>,
) -> crate::cli::Result<Loaded> {
    let value = aw_config::parse_value(&bytes)?;
    if value["apiVersion"] != "aw/v1alpha2" {
        aw_config::Validator::new()?.parse(&bytes)?;
        return Ok(Loaded {
            bytes,
            source_sha256: None,
            mapping_sha256: None,
            provider_versions: BTreeMap::new(),
        });
    }
    let policy = ShortPolicy::parse(&bytes)?;
    let binding = binding.map_or_else(|| default_binding(config), Path::to_path_buf);
    let binding_bytes =
        crate::cli::read_file(&binding, aw_config::MAX_DOCUMENT_BYTES).map_err(|error| {
            format!(
                "short policy requires deployment binding {}: {error}",
                binding.display()
            )
        })?;
    let deployment = Deployment::parse(&binding_bytes)?;
    let expanded = policy.expand(&deployment, aw_adapter::policies())?;
    Ok(Loaded {
        source_sha256: Some(expanded.source_sha256().to_owned()),
        mapping_sha256: Some(expanded.mapping_sha256().to_owned()),
        provider_versions: expanded.provider_versions().clone(),
        bytes: expanded.into_bytes(),
    })
}
