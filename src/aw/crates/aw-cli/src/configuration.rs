//! Load legacy configurations or expand a short policy at the deployment boundary.

use aw_config::{default_binding, Deployment, ShortPolicy};
use std::collections::BTreeMap;
use std::path::Path;

/// Configuration bytes plus provenance when a short policy was expanded.
pub struct Loaded {
    /// Original v1alpha1 bytes or deterministic expanded JSON bytes.
    pub bytes: Vec<u8>,
    /// SHA-256 of the user-owned short-policy bytes.
    pub source_sha256: Option<String>,
    /// SHA-256 of the applied Adapter catalog and target mappings.
    pub mapping_sha256: Option<String>,
    /// Manifest versions keyed by enabled Provider ID.
    pub provider_versions: BTreeMap<String, String>,
}

/// Load one execution configuration without changing legacy raw-byte semantics.
///
/// Short policies expand once through the Adapter catalog. Their binding contains
/// target argv and Provider locations; neither is rediscovered during tool calls.
pub fn load(config: &Path, binding: Option<&Path>) -> crate::cli::Result<Loaded> {
    load_with(config, Binding::Selectable(binding))
}

fn read_document(path: &Path) -> crate::cli::Result<Vec<u8>> {
    crate::cli::read_file(path, aw_config::MAX_DOCUMENT_BYTES)
}

pub(crate) fn load_with(config: &Path, binding: Binding<'_>) -> crate::cli::Result<Loaded> {
    expand(config, read_document(config)?, binding, read_document)
}

/// Expand bytes already read through a command's existing secure file boundary.
pub fn from_bytes(
    config: &Path,
    bytes: Vec<u8>,
    binding: Option<&Path>,
) -> crate::cli::Result<Loaded> {
    expand(config, bytes, Binding::Selectable(binding), read_document)
}

/// A validation baseline always uses its own deployment.
pub(crate) enum Binding<'a> {
    Selectable(Option<&'a Path>),
    // With separate update inputs, either short policy can use the binding.
    Shared(Option<&'a Path>),
    Baseline,
}

/// Resolve the deployment for this input, preserving full configuration bytes.
pub(crate) fn expand(
    config: &Path,
    bytes: Vec<u8>,
    binding: Binding<'_>,
    read_binding: fn(&Path) -> crate::cli::Result<Vec<u8>>,
) -> crate::cli::Result<Loaded> {
    let value = aw_config::parse_value(&bytes)?;
    if value["apiVersion"] != "aw/v1alpha2" {
        aw_config::Validator::new()?.parse(&bytes)?;
        if matches!(binding, Binding::Selectable(Some(_))) {
            return Err("--binding requires an aw/v1alpha2 short policy".into());
        }
        return Ok(Loaded {
            bytes,
            source_sha256: None,
            mapping_sha256: None,
            provider_versions: BTreeMap::new(),
        });
    }
    let policy = ShortPolicy::parse(&bytes)?;
    let (binding, recovery) = match binding {
        Binding::Selectable(path) | Binding::Shared(path) => (path, "pass --binding explicitly"),
        Binding::Baseline => (None, "compare against an expanded aw/v1alpha1 baseline"),
    };
    let binding_path = binding.map_or_else(|| default_binding(config), Path::to_path_buf);
    let binding_bytes = read_binding(&binding_path).map_err(|error| {
        format!(
            "short policy requires deployment binding {}: {error}",
            binding_path.display()
        )
    })?;
    let deployment = Deployment::parse(&binding_bytes)?;
    if let (None, Some(expected)) = (binding, deployment.policy_file()) {
        if config.file_name().and_then(|name| name.to_str()) != Some(expected) {
            return Err(format!(
                "default deployment binding {} belongs to {expected:?}. Initialize a matching binding for {} or {recovery}.",
                binding_path.display(), config.display()
            ).into());
        }
    }
    let expanded = policy.expand(&deployment, aw_adapter::policies())?;
    Ok(Loaded {
        source_sha256: Some(expanded.source_sha256().to_owned()),
        mapping_sha256: Some(expanded.mapping_sha256().to_owned()),
        provider_versions: expanded.provider_versions().clone(),
        bytes: expanded.into_bytes(),
    })
}
