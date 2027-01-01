//! Embedded, version-pinned application schema; no external schema registry.

use asc_policy_types::cedar::CedarSchemaReference;
use asc_policy_types::identifiers::{ResourceId, Revision};
use cedar_policy::{Schema, Validator};
use once_cell::sync::OnceCell;

use crate::CedarError;

/// Shared system-protection schema identity.
pub const SCHEMA_ID: &str = "seccore.system";
/// Revision of the embedded field and action contract.
pub const SCHEMA_REVISION: u32 = 3;
/// Cedar definitions shared by frontend validation and runtime request mapping.
pub const SCHEMA_TEXT: &str = include_str!("../schema/seccore.cedarschema");

/// Embedded schema identity and immutable revision as a source reference.
///
/// # Panics
/// Panics only if the embedded constants stop being a valid identity or a
/// non-zero revision, which their definitions cannot express.
#[must_use]
pub fn embedded_reference() -> CedarSchemaReference {
    CedarSchemaReference {
        schema_id: ResourceId::new(SCHEMA_ID).expect("schema identity is a valid resource id"),
        revision: Revision::new(SCHEMA_REVISION).expect("schema revision is non-zero"),
    }
}

/// Checks that a source names the schema supported by this frontend.
///
/// # Errors
/// Rejects an unknown schema identity or revision.
pub fn validate_reference(reference: &CedarSchemaReference) -> Result<(), CedarError> {
    if reference.schema_id.as_str() != SCHEMA_ID || reference.revision.get() != SCHEMA_REVISION {
        return Err(CedarError::UnsupportedSchema {
            schema_id: reference.schema_id.to_string(),
            revision: reference.revision.get(),
        });
    }
    Ok(())
}

/// Resolves the exact embedded revision without falling back to another.
///
/// # Errors
/// Rejects unknown identities/revisions and malformed embedded definitions.
pub fn load_schema(reference: &CedarSchemaReference) -> Result<Schema, CedarError> {
    shared_schema(reference).cloned()
}

/// Borrows the same immutable schema used for policy admission.
///
/// # Errors
/// Rejects unknown references and malformed embedded definitions.
pub fn shared_schema(reference: &CedarSchemaReference) -> Result<&'static Schema, CedarError> {
    Ok(validator(reference)?.schema())
}

pub(super) fn validator(
    reference: &CedarSchemaReference,
) -> Result<&'static Validator, CedarError> {
    // The binary embeds one revision. A hit must still reject other identities and revisions.
    static VALIDATOR: OnceCell<Validator> = OnceCell::new();
    validate_reference(reference)?;
    VALIDATOR.get_or_try_init(|| {
        let (schema, _) = Schema::from_cedarschema_str(SCHEMA_TEXT).map_err(Box::new)?;
        Ok(Validator::new(schema))
    })
}
