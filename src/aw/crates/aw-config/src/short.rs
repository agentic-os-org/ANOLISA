//! Parsing for the user-owned capability policy, without deployment discovery.

use crate::{parse_value, Error};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::sync::OnceLock;

/// Authoritative short-policy shape for offline editor tooling.
pub const SHORT_SCHEMA: &str = include_str!("../schemas/configuration-v1alpha2.schema.json");

/// A validated `aw/v1alpha2` document and its original bytes.
pub struct ShortPolicy {
    document: Value,
    bytes: Vec<u8>,
}

impl ShortPolicy {
    /// Parse one capability policy without reading targets or Provider installations.
    ///
    /// # Errors
    /// Rejects malformed YAML, unknown fields, unsupported policy values and an
    /// invalid bundled short-policy schema.
    pub fn parse(input: &[u8]) -> Result<Self, Error> {
        static VALIDATOR: OnceLock<Result<jsonschema::Validator, ()>> = OnceLock::new();
        let validator = VALIDATOR
            .get_or_init(|| {
                let schema: Value = serde_json::from_str(SHORT_SCHEMA).map_err(|_| ())?;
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
        Ok(Self {
            document,
            bytes: input.to_vec(),
        })
    }

    /// Borrow the validated user-owned document.
    pub fn as_value(&self) -> &Value {
        &self.document
    }

    /// Return the SHA-256 of the exact user-supplied bytes.
    pub fn source_sha256(&self) -> String {
        format!("{:x}", Sha256::digest(&self.bytes))
    }

    /// Whether enforced Shell scanning is requested.
    pub fn shell_scan(&self) -> bool {
        self.document["policies"].get("shell_scan").is_some()
    }

    /// Whether best-effort tool-output compression is requested.
    pub fn tool_output_compression(&self) -> bool {
        self.document["policies"]
            .get("tool_output_compression")
            .is_some()
    }
}
