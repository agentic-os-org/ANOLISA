#![forbid(unsafe_code)]
//! Side-effect-free parsing of desired AW configuration, separate from wire records.
//!
//! A valid document is not an installed binding or a capability grant. Provider
//! discovery, private configuration validation and native effect admission belong
//! to the service and adapter layers; this crate never starts those components.

pub mod instrumentation;
pub mod native;
pub mod requirements;
pub mod service_paths;

mod http_hosts;
pub use http_hosts::{direct_model_transport, plaintext_http_hosts};

mod expand;
mod parsing;
mod policy_update;
mod short;
mod validation;

pub use expand::{
    parse_capability_manifest, AdapterPolicy, Deployment, ExpandedPolicy, ShellTool,
    DEPLOYMENT_SCHEMA,
};
pub use short::{ShortPolicy, SHORT_SCHEMA};

use serde_json::Value;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

/// Return the sibling `<policy-stem>.deployment.json` for a short policy.
pub fn default_binding(config: &Path) -> PathBuf {
    config.with_extension("deployment.json")
}

/// Authoritative configuration shape, available to offline editor tooling.
pub const SCHEMA: &str = include_str!("../schemas/configuration-v1alpha1.schema.json");
/// Default command contract for a normalized event and a bounded decision.
pub const HOOK_PROTOCOL: &str = "aw-hook/v1alpha1";
/// Maximum stdout size in bytes for default boolean Hooks.
pub const MAX_BOOLEAN_BYTES: usize = 32;
/// Maximum stdout or denial message size in bytes for `reply: decision`.
pub const MAX_DECISION_BYTES: usize = 64 * 1024;
/// Structured Provider process protocol selected by desired configuration.
pub const PROVIDER_PROTOCOL: &str = "aw-provider/v1alpha2";
/// Maximum input and expanded JSON size in bytes.
pub const MAX_DOCUMENT_BYTES: usize = 4 * 1024 * 1024;
/// Upper bound for automatically derived event budgets and standard routes.
pub const DEFAULT_MAX_BUDGET_MS: u64 = 55_000;
/// Maximum nesting depth, including Provider-owned configuration.
pub const MAX_DEPTH: usize = 32;

/// Parses one bounded YAML or JSON value without checking configuration shape.
///
/// Use this for editor definitions, then validate the complete edited document
/// with [`Validator`]. Mapping keys remain strings and scalar types are retained.
///
/// # Errors
/// Rejects duplicate keys, ambiguous YAML constructs, non-JSON scalars, multiple
/// documents and input exceeding the byte, expansion or nesting limits.
/// Diagnostics omit the supplied values.
pub fn parse_value(input: &[u8]) -> Result<Value, Error> {
    parsing::parse(input)
}

/// Formats an optional one-based source location as ` (line L, column C)`.
fn location(line: Option<usize>, column: Option<usize>) -> String {
    match (line, column) {
        (Some(line), Some(column)) => format!(" (line {line}, column {column})"),
        (Some(line), None) => format!(" (line {line})"),
        _ => String::new(),
    }
}

/// Errors report locations and constraints without printing configuration values.
#[derive(Debug, thiserror::Error)]
pub enum Error {
    /// Invalid, ambiguous, oversized or excessively nested YAML/JSON.
    #[error("invalid AW configuration: {reason}{}", location(*.line, *.column))]
    Document {
        /// Constraint that failed, without source text.
        reason: &'static str,
        /// One-based source line when the parser provides a location.
        line: Option<usize>,
        /// One-based source column when the parser provides a location.
        column: Option<usize>,
    },
    /// The schema bundled with this build could not be compiled.
    #[error("invalid bundled AW configuration schema")]
    InvalidSchema,
    /// A validated JSON-compatible document could not be serialized.
    #[error("AW configuration serialization failed: {0}")]
    Serialization(#[from] serde_json::Error),
    /// A field violates the public shape; both locations are JSON Pointers.
    #[error("AW configuration field {path}: {reason} ({constraint})")]
    Shape {
        /// Location in the supplied document.
        path: String,
        /// Human-readable constraint with instance values masked.
        reason: String,
        /// Location of the failed schema keyword.
        constraint: String,
    },
    /// A structurally valid field violates a cross-field rule.
    #[error("AW configuration field {path}: {reason}")]
    Invariant {
        /// Location in the supplied document.
        path: String,
        /// Failed constraint without configuration values.
        reason: &'static str,
    },
    /// A deployment binding cannot satisfy the requested short policy.
    #[error("AW policy deployment field {path}: {reason}")]
    Deployment {
        /// Location in the deployment or its embedded configuration.
        path: String,
        /// Failed binding constraint without configuration values.
        reason: String,
    },
}

/// Desired configuration that passed syntax, shape and static reference checks.
///
/// Omitted defaults remain omitted. This document contains no runtime status,
/// discovered capabilities or proof of successful Provider or Agent execution.
pub struct Configuration(Value);

impl Configuration {
    /// Borrows the validated JSON-compatible document without invoking providers.
    pub fn as_value(&self) -> &Value {
        &self.0
    }
}

/// Reusable offline validator compiled from the bundled configuration schema.
pub struct Validator(&'static jsonschema::Validator);

impl Validator {
    /// Reuses the process-wide schema without fetching network resources.
    ///
    /// # Errors
    /// Returns [`Error::InvalidSchema`] if the bundled schema is invalid.
    pub fn new() -> Result<Self, Error> {
        static SCHEMA_VALIDATOR: OnceLock<Result<jsonschema::Validator, ()>> = OnceLock::new();
        SCHEMA_VALIDATOR
            .get_or_init(|| {
                let schema: Value = serde_json::from_str(SCHEMA).map_err(|_| ())?;
                jsonschema::draft202012::options()
                    .offline()
                    .build(&schema)
                    .map_err(|_| ())
            })
            .as_ref()
            .map(Self)
            .map_err(|_| Error::InvalidSchema)
    }

    /// Parses one bounded YAML (or JSON) document and checks static invariants.
    ///
    /// # Errors
    /// Rejects duplicate keys, invalid public fields, unresolved Provider/guard
    /// references and inconsistent event actions. Provider-owned `config` stays
    /// opaque JSON; its schema and requested capabilities require later admission.
    pub fn parse(&self, input: &[u8]) -> Result<Configuration, Error> {
        let document = parse_value(input)?;
        if let Some(providers) = document["spec"]["providers"].as_object() {
            for provider in providers.values() {
                if provider["protocol"].as_str().is_some_and(|version| {
                    version.starts_with("aw-provider/") && version != PROVIDER_PROTOCOL
                }) {
                    return Err(Error::Invariant {
                        path: "/spec/providers/*/protocol".into(),
                        reason:
                            "Provider protocol version mismatch (expected aw-provider/v1alpha2)",
                    });
                }
            }
        }
        self.0.validate(&document).map_err(|error| Error::Shape {
            path: error.instance_path().to_string(),
            reason: error.masked().to_string(),
            constraint: error.schema_path().to_string(),
        })?;
        validation::validate(&document)?;
        native::validate(&document)?;
        Ok(Configuration(document))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn shared_schema_keeps_document_validation_independent() {
        let first = Validator::new().unwrap();
        let second = Validator::new().unwrap();
        assert!(std::ptr::eq(first.0, second.0));
        let example = include_bytes!("../examples/aw.minimal.yaml");
        assert!(first.parse(example).is_ok());
        assert!(second.parse(b"{}").is_err());
        assert!(second.parse(example).is_ok());
    }
}
