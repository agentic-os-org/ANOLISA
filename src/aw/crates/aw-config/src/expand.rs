//! Deterministic expansion from capability intent into the existing execution configuration.

use crate::{parse_value, Configuration, Error, ShortPolicy, Validator};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::OnceLock;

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
                "deployment bindings contain targets and Providers; custom Hooks remain in aw/v1alpha1",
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

    /// Borrow the deployment document.
    pub fn as_value(&self) -> &Value {
        &self.document
    }

    fn validate_references(&self) -> Result<(), Error> {
        let agents = self.configuration.as_value()["spec"]["agents"]
            .as_object()
            .ok_or_else(|| deployment_error("/configuration/spec/agents", "expected an object"))?;
        for (capability, binding) in self.document["capabilities"]
            .as_object()
            .into_iter()
            .flatten()
        {
            let provider = binding["provider"].as_str().unwrap_or_default();
            if !self.configuration.as_value()["spec"]["providers"]
                .as_object()
                .is_some_and(|providers| providers.contains_key(provider))
            {
                return Err(deployment_error(
                    format!("/capabilities/{capability}/provider"),
                    "Provider is not declared by the bound configuration",
                ));
            }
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
        format!("{:x}", Sha256::digest(&self.bytes))
    }

    /// Provider versions selected by the deployment for enabled capabilities.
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
        let mut effective = deployment.configuration.as_value().clone();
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
        let mut before_steps = Vec::new();
        let mut after_steps = Vec::new();
        let mut selectors = BTreeMap::new();

        if self.shell_scan() {
            let binding = capability(deployment, "shell_scan")?;
            let provider = binding["provider"].as_str().unwrap_or_default().to_owned();
            provider_versions.insert(
                "shell_scan".into(),
                binding["version"].as_str().unwrap_or_default().to_owned(),
            );
            let tools = collect_tools(deployment, &catalog, &mut selectors)?;
            let tool_config = tools
                .iter()
                .map(|(name, pointer)| {
                    (
                        name.clone(),
                        json!({"language":"bash", "input_pointer":pointer}),
                    )
                })
                .collect::<Map<_, _>>();
            let provider_value = &mut effective["spec"]["providers"][&provider];
            provider_value["config"] = json!({
                "version":1,
                "mode":"block",
                "unmapped_tool":"error",
                "tools":tool_config,
            });
            mapping_fingerprint.insert("selectors".into(), json!(selectors));
            let mut groups = BTreeMap::<_, Vec<_>>::new();
            for (target, tools) in selectors {
                groups.entry(tools).or_default().push(target);
            }
            let multiple = groups.len() > 1;
            for (index, (tools, targets)) in groups.into_iter().enumerate() {
                let mut selection = json!({"tools":tools});
                let suffix = if multiple {
                    selection["agents"] = json!(targets);
                    format!("-{}", index + 1)
                } else {
                    String::new()
                };
                before_steps.push(json!({
                    "id":format!("shell-scan{suffix}"),
                    "match":selection,
                    "provider":provider,
                    "operation":"scan_code",
                    "effects":["observe","block"],
                    "on_error":"block"
                }));
                after_steps.push(json!({
                    "id":format!("shell-observe{suffix}"),
                    "match":selection,
                    "provider":provider,
                    "operation":"observe_tool",
                    "effects":["observe"],
                    "on_error":"report"
                }));
            }
            mapping_fingerprint.insert("shell_tools".into(), serde_json::to_value(tools)?);
        }

        if self.tool_output_compression() {
            let binding = capability(deployment, "tool_output_compression")?;
            let provider = binding["provider"].as_str().unwrap_or_default().to_owned();
            provider_versions.insert(
                "tool_output_compression".into(),
                binding["version"].as_str().unwrap_or_default().to_owned(),
            );
            effective["spec"]["providers"][&provider]["config"] =
                json!({"version":1, "best_effort":true});
            after_steps.push(json!({
                "id":"compress-output",
                "provider":provider,
                "operation":"post_tool",
                "effects":["replace_result"],
                "on_error":"report"
            }));
        }

        if !before_steps.is_empty() {
            effective["spec"]["events"]["tool.before"] = json!({
                "enabled":true,
                "required":true,
                "steps":before_steps
            });
        }
        if !after_steps.is_empty() {
            effective["spec"]["events"]["tool.after"] = json!({
                "enabled":true,
                "required":true,
                "steps":after_steps
            });
        }
        let bytes = serde_json::to_vec(&effective)?;
        let configuration = Validator::new()?.parse(&bytes)?;
        let mapping_bytes = serde_json::to_vec(&mapping_fingerprint)?;
        Ok(ExpandedPolicy {
            configuration,
            bytes,
            source_sha256: self.source_sha256(),
            mapping_sha256: format!("{:x}", Sha256::digest(mapping_bytes)),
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

fn capability<'a>(deployment: &'a Deployment, name: &str) -> Result<&'a Value, Error> {
    deployment.document["capabilities"]
        .get(name)
        .ok_or_else(|| {
            deployment_error(
                format!("/capabilities/{name}"),
                "install and bind a Provider for the enabled policy",
            )
        })
}

fn collect_tools(
    deployment: &Deployment,
    catalog: &BTreeMap<&str, &AdapterPolicy>,
    selectors: &mut BTreeMap<String, BTreeSet<String>>,
) -> Result<BTreeMap<String, String>, Error> {
    let agents = deployment.configuration.as_value()["spec"]["agents"]
        .as_object()
        .ok_or_else(|| deployment_error("/configuration/spec/agents", "expected an object"))?;
    let target_bindings = deployment
        .document
        .get("targets")
        .and_then(Value::as_object);
    let mut tools = BTreeMap::new();
    for (target, agent) in agents {
        let adapter_name = agent["adapter"].as_str().ok_or_else(|| {
            deployment_error(
                format!("/configuration/spec/agents/{target}/adapter"),
                "expected a name",
            )
        })?;
        let adapter = catalog.get(adapter_name).ok_or_else(|| {
            deployment_error(
                format!("/configuration/spec/agents/{target}/adapter"),
                format!("no short-policy mapping for Adapter {adapter_name}"),
            )
        })?;
        let bound = target_bindings
            .and_then(|targets| targets.get(target))
            .map(|target| target["shell_tools"].as_array());
        if bound.is_some() && !adapter.allow_target_tools {
            return Err(deployment_error(
                format!("/targets/{target}/shell_tools"),
                "this Adapter does not accept application-supplied Shell mappings",
            ));
        }
        let selectors = selectors.entry(target.clone()).or_default();
        if let Some(bound) = bound {
            for (index, tool) in bound.into_iter().flatten().enumerate() {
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
                insert_tool(
                    &mut tools,
                    selectors,
                    adapter_name,
                    tool["native_name"].as_str().unwrap_or_default(),
                    tool["provider_name"].as_str().unwrap_or_default(),
                    tool["input_pointer"].as_str().unwrap_or_default(),
                )?;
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
                    adapter_name,
                    tool.native_name,
                    tool.provider_name,
                    tool.input_pointer,
                )?;
            }
        }
    }
    Ok(tools)
}

fn insert_tool(
    tools: &mut BTreeMap<String, String>,
    selectors: &mut BTreeSet<String>,
    adapter: &str,
    native: &str,
    provider: &str,
    pointer: &str,
) -> Result<(), Error> {
    if let Some(existing) = tools.insert(provider.to_owned(), pointer.to_owned()) {
        if existing != pointer {
            return Err(deployment_error(
                "/capabilities/shell_scan",
                format!("Provider tool {provider} has conflicting command pointers"),
            ));
        }
    }
    selectors.insert(format!("native:{adapter}:{native}"));
    Ok(())
}

fn deployment_error(path: impl Into<String>, reason: impl Into<String>) -> Error {
    Error::Deployment {
        path: path.into(),
        reason: reason.into(),
    }
}
