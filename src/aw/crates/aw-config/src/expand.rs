//! Deterministic expansion from capability intent into the existing execution configuration.

use crate::{parse_value, Configuration, Error, ShortPolicy, Validator};
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::OnceLock;

mod composition;

/// Deployment schema consumed at configuration and instance-preparation boundaries.
pub const DEPLOYMENT_SCHEMA: &str = include_str!("../schemas/deployment-v1alpha1.schema.json");

/// One native Shell dialect and the corresponding Provider input projection.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ShellTool {
    /// Exact native name used by `native:<adapter>:<name>` selectors.
    pub native_name: &'static str,
    /// Case-sensitive normalized name used by the capability Provider.
    pub provider_name: &'static str,
    /// JSON Pointer into `event.tool.input` selecting a command string.
    pub input_pointer: &'static str,
}

/// Adapter-owned policy mapping for one or more native entrypoints.
#[derive(Clone, Copy, Debug)]
pub struct AdapterPolicy {
    /// Registered Adapter identity.
    pub adapter: &'static str,
    /// Default Shell mappings for the selected entrypoint.
    pub shell_tools: &'static [ShellTool],
    /// Result slots that the native Adapter may project and replace.
    pub result_pointers: &'static [&'static str],
    /// Whether an application or entrypoint binding may supply the exact tools.
    pub allow_target_tools: bool,
}

/// Parse a standalone JSON manifest with the same schema used by [`Deployment`].
///
/// The returned document includes private configuration. Callers must select
/// the public fields before displaying it.
///
/// # Errors
/// Rejects invalid JSON, duplicate or merge keys, unsupported numbers, documents
/// over the size or depth limits and declarations that violate the schema.
pub fn parse_capability_manifest(bytes: &[u8]) -> Result<Value, Error> {
    let manifest = crate::parsing::checked_json(bytes)?;
    composition::validate_manifest(&manifest)?;
    Ok(manifest)
}

/// A validated deployment binding for short-policy expansion.
pub struct Deployment {
    document: Value,
    configuration: Configuration,
}

impl Deployment {
    /// Parse a deployment without probing Agents or Providers.
    ///
    /// # Errors
    /// Rejects unknown fields, invalid bindings, nonempty binding events and an
    /// invalid embedded `aw/v1alpha1` configuration.
    pub fn parse(input: &[u8]) -> Result<Self, Error> {
        static VALIDATOR: OnceLock<Result<jsonschema::Validator, ()>> = OnceLock::new();
        let validator = VALIDATOR
            .get_or_init(|| {
                let schema: Value = serde_json::from_str(DEPLOYMENT_SCHEMA).map_err(|_| ())?;
                jsonschema::draft202012::options()
                    .offline()
                    .build(&schema)
                    .map_err(|_| ())
            })
            .as_ref()
            .map_err(|_| Error::InvalidSchema)?;
        let document = parse_value(input)?;
        validator
            .validate(&document)
            .map_err(|error| Error::Shape {
                path: error.instance_path().to_string(),
                reason: error.masked().to_string(),
                constraint: error.schema_path().to_string(),
            })?;
        if document["configuration"]["spec"]["events"] != json!({}) {
            return Err(deployment_error(
                "/configuration/spec/events",
                "deployment bindings must have empty events",
            ));
        }
        let configuration =
            Validator::new()?.parse(&serde_json::to_vec(&document["configuration"])?)?;
        let deployment = Self {
            document,
            configuration,
        };
        deployment.validate_references()?;
        Ok(deployment)
    }

    /// Return the policy filename recorded for default binding lookup, if present.
    pub fn policy_file(&self) -> Option<&str> {
        self.document["policy_file"].as_str()
    }

    /// Borrow the deployment document.
    pub fn as_value(&self) -> &Value {
        &self.document
    }

    fn validate_references(&self) -> Result<(), Error> {
        let agents = self.configuration.as_value()["spec"]["agents"]
            .as_object()
            .ok_or_else(|| deployment_error("/configuration/spec/agents", "expected an object"))?;
        for (provider, manifest) in self.document["capabilities"]
            .as_object()
            .ok_or(Error::InvalidSchema)?
        {
            if self.configuration.as_value()["spec"]["providers"][provider]["protocol"]
                != crate::PROVIDER_PROTOCOL
            {
                return Err(deployment_error(
                    format!("/capabilities/{provider}"),
                    "manifest requires a bound structured Provider",
                ));
            }
            composition::validate_manifest(manifest)?;
        }
        for target in self
            .document
            .get("targets")
            .and_then(Value::as_object)
            .into_iter()
            .flat_map(|targets| targets.keys())
        {
            if !agents.contains_key(target) {
                return Err(deployment_error(
                    format!("/targets/{target}"),
                    "target is not declared by the bound configuration",
                ));
            }
        }
        Ok(())
    }
}

/// Fully validated execution configuration and its separate provenance digests.
pub struct ExpandedPolicy {
    configuration: Configuration,
    bytes: Vec<u8>,
    source_sha256: String,
    mapping_sha256: String,
    provider_versions: BTreeMap<String, String>,
}

impl ExpandedPolicy {
    /// Borrow the existing execution configuration consumed by Core and Host.
    pub fn configuration(&self) -> &Configuration {
        &self.configuration
    }

    /// Borrow deterministic JSON bytes used for service setup and task snapshots.
    pub fn as_bytes(&self) -> &[u8] {
        &self.bytes
    }

    /// SHA-256 of the exact short-policy source bytes.
    pub fn source_sha256(&self) -> &str {
        &self.source_sha256
    }

    /// SHA-256 of the applied Adapter and target mapping declarations.
    pub fn mapping_sha256(&self) -> &str {
        &self.mapping_sha256
    }

    /// SHA-256 of the expanded JSON bytes, equal to the effective runtime revision.
    pub fn effective_revision(&self) -> String {
        aw_contracts::canonical::digest(&self.bytes)
    }

    /// Manifest versions keyed by enabled Provider ID.
    pub fn provider_versions(&self) -> &BTreeMap<String, String> {
        &self.provider_versions
    }

    /// Convert into deterministic execution bytes without reparsing YAML.
    pub fn into_bytes(self) -> Vec<u8> {
        self.bytes
    }
}

impl ShortPolicy {
    /// Expand capability intent using bound targets, Providers and Adapter mappings.
    ///
    /// # Errors
    /// Rejects missing capabilities or mappings, ambiguous Provider input paths,
    /// unauthorized target mappings and an invalid expanded execution document.
    pub fn expand(
        &self,
        deployment: &Deployment,
        adapters: &[AdapterPolicy],
    ) -> Result<ExpandedPolicy, Error> {
        let catalog = adapter_map(adapters)?;
        validate_target_tools(deployment, &catalog)?;
        let mut effective = deployment.configuration.as_value().clone();
        effective["spec"]["execution"]["explicit_hooks"] = json!(true);
        let mut provider_versions = BTreeMap::new();
        let mut mapping_fingerprint = Map::new();
        let catalog_fingerprint = catalog
            .iter()
            .map(|(name, adapter)| {
                json!({
                    "adapter":name,
                    "shell_tools":adapter.shell_tools.iter().map(|tool| json!({
                        "native_name":tool.native_name,
                        "provider_name":tool.provider_name,
                        "input_pointer":tool.input_pointer,
                    })).collect::<Vec<_>>(),
                    "result_pointers":adapter.result_pointers,
                    "allow_target_tools":adapter.allow_target_tools,
                })
            })
            .collect::<Vec<_>>();
        mapping_fingerprint.insert("catalog".into(), json!(catalog_fingerprint));
        composition::compile(
            self,
            deployment,
            &catalog,
            &mut effective,
            &mut provider_versions,
            &mut mapping_fingerprint,
        )?;
        let bytes = serde_json::to_vec(&effective)?;
        let configuration = Validator::new()?.parse(&bytes)?;
        let mapping_bytes = serde_json::to_vec(&mapping_fingerprint)?;
        Ok(ExpandedPolicy {
            configuration,
            bytes,
            source_sha256: self.source_sha256(),
            mapping_sha256: aw_contracts::canonical::digest(&mapping_bytes),
            provider_versions,
        })
    }
}

fn adapter_map(adapters: &[AdapterPolicy]) -> Result<BTreeMap<&str, &AdapterPolicy>, Error> {
    let mut catalog = BTreeMap::new();
    for adapter in adapters {
        if catalog.insert(adapter.adapter, adapter).is_some() {
            return Err(deployment_error(
                "/adapters",
                format!("duplicate Adapter policy: {}", adapter.adapter),
            ));
        }
    }
    Ok(catalog)
}

fn target_adapter<'a>(
    target: &str,
    agent: &Value,
    catalog: &BTreeMap<&str, &'a AdapterPolicy>,
) -> Result<&'a AdapterPolicy, Error> {
    let path = || format!("/configuration/spec/agents/{target}/adapter");
    let name = agent["adapter"]
        .as_str()
        .ok_or_else(|| deployment_error(path(), "expected a name"))?;
    catalog.get(name).copied().ok_or_else(|| {
        deployment_error(
            path(),
            format!("no short-policy mapping for Adapter {name}"),
        )
    })
}

// Explicit mappings must be valid even when the policy never requests Shell tools.
fn validate_target_tools(
    deployment: &Deployment,
    catalog: &BTreeMap<&str, &AdapterPolicy>,
) -> Result<(), Error> {
    let Some(targets) = deployment.document["targets"].as_object() else {
        return Ok(());
    };
    let agents = &deployment.configuration.as_value()["spec"]["agents"];
    for (target, binding) in targets {
        let adapter = target_adapter(target, &agents[target], catalog)?;
        if !adapter.allow_target_tools {
            return Err(deployment_error(
                format!("/targets/{target}/shell_tools"),
                "this Adapter does not accept application-supplied Shell mappings",
            ));
        }
        let tools = binding["shell_tools"]
            .as_array()
            .ok_or(Error::InvalidSchema)?;
        for (index, tool) in tools.iter().enumerate() {
            // Application-bound dialects pass the tool name through to the Provider.
            if tool["native_name"] != tool["provider_name"]
                || tool["native_name"]
                    .as_str()
                    .is_none_or(|name| name.trim().is_empty() || name == "*")
            {
                return Err(deployment_error(
                    format!("/targets/{target}/shell_tools/{index}"),
                    "bind the exact reported tool name in both native_name and provider_name",
                ));
            }
        }
    }
    Ok(())
}

fn collect_tools(
    deployment: &Deployment,
    catalog: &BTreeMap<&str, &AdapterPolicy>,
    selectors: &mut BTreeMap<String, BTreeSet<String>>,
) -> Result<BTreeSet<(String, String)>, Error> {
    let agents = deployment.configuration.as_value()["spec"]["agents"]
        .as_object()
        .ok_or_else(|| deployment_error("/configuration/spec/agents", "expected an object"))?;
    let mut tools = BTreeSet::new();
    for (target, agent) in agents {
        let adapter = target_adapter(target, agent, catalog)?;
        let selectors = selectors.entry(target.clone()).or_default();
        if let Some(bound) = deployment.document["targets"][target]["shell_tools"].as_array() {
            for tool in bound {
                insert_tool(
                    &mut tools,
                    selectors,
                    adapter.adapter,
                    tool["native_name"].as_str().unwrap_or_default(),
                    tool["provider_name"].as_str().unwrap_or_default(),
                    tool["input_pointer"].as_str().unwrap_or_default(),
                );
            }
        } else {
            if adapter.shell_tools.is_empty() {
                return Err(deployment_error(
                    format!("/targets/{target}/shell_tools"),
                    "bind the application's actual Shell tool and command pointer",
                ));
            }
            for tool in adapter.shell_tools {
                insert_tool(
                    &mut tools,
                    selectors,
                    adapter.adapter,
                    tool.native_name,
                    tool.provider_name,
                    tool.input_pointer,
                );
            }
        }
    }
    Ok(tools)
}

fn insert_tool(
    tools: &mut BTreeSet<(String, String)>,
    selectors: &mut BTreeSet<String>,
    adapter: &str,
    native: &str,
    provider: &str,
    pointer: &str,
) {
    tools.insert((provider.to_owned(), pointer.to_owned()));
    selectors.insert(format!("native:{adapter}:{native}"));
}

fn deployment_error(path: impl Into<String>, reason: impl Into<String>) -> Error {
    Error::Deployment {
        path: path.into(),
        reason: reason.into(),
    }
}
