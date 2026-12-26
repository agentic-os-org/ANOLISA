//! Public declarations from capability manifests owned by installed extensions.

use crate::{
    database::Inventory,
    require,
    store::{database, description::identifier},
    Error,
};
use aw_config::MAX_DOCUMENT_BYTES;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};

/// One installed manifest, independent of any active policy or target.
#[derive(Debug, Serialize)]
pub struct Provider {
    /// Name under the short policy's providers key.
    pub provider: String,
    /// Provider-declared manifest version.
    pub manifest_version: String,
    /// Selectable capabilities in name order.
    pub capabilities: Vec<Capability>,
}

/// Only the public selection and Hook fields cross the package boundary.
#[derive(Debug, Deserialize, Serialize)]
pub struct Capability {
    /// Key within the Provider's capability map.
    #[serde(skip_deserializing)]
    pub name: String,
    /// Accepted assurance modes.
    pub modes: Vec<String>,
    /// Tool selection class before Adapter mapping.
    pub tool_class: String,
    /// Declared semantic Hooks in manifest order.
    pub bindings: Vec<Binding>,
}

/// A semantic Hook declaration before target-specific expansion.
#[derive(Debug, Deserialize, Serialize)]
pub struct Binding {
    /// Manifest-local identifier.
    pub id: String,
    /// Semantic Hook name.
    pub event: String,
    /// Provider operation.
    pub operation: String,
    /// Declared effects before assurance-mode selection.
    pub effects: Vec<String>,
}

impl Inventory {
    /// Read registered capability manifests, optionally for one exact Provider name.
    ///
    /// # Errors
    /// Rejects inaccessible, changed, oversized or invalid manifests without
    /// publishing partial results or exposing private configuration fields.
    pub fn capabilities(&self, selected: Option<&str>) -> crate::Result<Vec<Provider>> {
        let mut providers = Vec::new();
        // Bound the aggregate input as well as each individual document.
        let mut remaining = database::MAX_DATABASE_BYTES;
        for installation in &self.installations {
            let files = installation.packages.iter().flat_map(|p| &p.files);
            let mut manifests = files
                .filter_map(|(path, payload)| {
                    let name = manifest_provider(path)?;
                    selected
                        .is_none_or(|id| id == name)
                        .then_some((name, path, payload))
                })
                .peekable();
            if manifests.peek().is_none() {
                continue;
            }
            let prefix = &installation.prefix;
            let _lock =
                database::shared_file_lock(&prefix.join(".local-install.lock")).map_err(|_| {
                    Error::Invalid("cannot lock the Provider installation for reading".into())
                })?;
            for (name, path, payload) in manifests {
                let limit = remaining.min(MAX_DOCUMENT_BYTES as u64);
                let bytes = database::safe_bytes(&prefix.join(path), limit).map_err(|_| {
                    let message =
                        "cannot read capability manifest. Run aw doctor or narrow the query";
                    Error::Invalid(message.into())
                })?;
                remaining -= bytes.len() as u64;
                require(
                    format!("{:x}", Sha256::digest(&bytes)) == payload.sha256,
                    "installed capability manifest changed. Run aw doctor",
                )?;
                providers.push(project(name, &bytes)?);
            }
        }
        providers.sort_by(|a, b| {
            a.provider
                .cmp(&b.provider)
                .then(a.manifest_version.cmp(&b.manifest_version))
        });
        Ok(providers)
    }
}

// The directory names the policy Provider. A bundle can have a different ID.
fn manifest_provider(path: &str) -> Option<&str> {
    let directory = path
        .strip_prefix("share/")?
        .strip_suffix("/capabilities.json")?;
    let (parent, name) = directory.rsplit_once('/')?;
    (parent == "aw/providers" || parent.ends_with("/aw/providers")).then_some(name)
}

fn invalid() -> Error {
    Error::Invalid("invalid Provider capability manifest".into())
}

// The manifest schema checks the object shape. Expansion interprets only
// $shell_tools in the values of private configuration fragments.
fn valid_template(value: &Value) -> bool {
    match value {
        Value::Array(items) => items.iter().all(valid_template),
        Value::Object(fields) => match fields.get("$shell_tools") {
            Some(row) => fields.len() == 1 && row.is_object(),
            None => fields.values().all(valid_template),
        },
        _ => true,
    }
}

fn check_config(config: &Value) -> crate::Result<()> {
    let fields = config.as_object().ok_or_else(invalid)?;
    if !fields.values().all(valid_template) {
        return Err(invalid());
    }
    Ok(())
}

fn project(provider: &str, bytes: &[u8]) -> crate::Result<Provider> {
    identifier(provider).map_err(|_| invalid())?;
    let manifest = aw_config::parse_capability_manifest(bytes).map_err(|_| invalid())?;
    if let Some(config) = manifest.get("config") {
        check_config(config)?;
    }
    let mut capabilities = Vec::new();
    for (name, entry) in manifest["capabilities"].as_object().ok_or_else(invalid)? {
        if let Some(config) = entry.get("config") {
            check_config(config)?;
        }
        if let Some(Value::Object(modes)) = entry.get("mode_config") {
            for config in modes.values() {
                check_config(config)?;
            }
        }
        let mut capability = Capability::deserialize(entry).map_err(|_| invalid())?;
        capability.name = name.clone();
        capabilities.push(capability);
    }
    let manifest_version = manifest["version"].as_str().ok_or_else(invalid)?.to_owned();
    capabilities.sort_by(|a, b| a.name.cmp(&b.name));
    Ok(Provider {
        provider: provider.into(),
        manifest_version,
        capabilities,
    })
}
