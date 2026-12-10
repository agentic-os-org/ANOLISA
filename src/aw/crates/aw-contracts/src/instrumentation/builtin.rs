//! Profiles compiled into this build; configuration never resolves filesystem paths.

use super::{InstrumentationProfile, Origin};
use crate::Error;
use std::{collections::BTreeSet, sync::OnceLock};

const DOCUMENTS: &[&[u8]] = &[
    include_bytes!("builtin/mcp.client.python.json"),
    include_bytes!("builtin/mcp.client.ts.json"),
    #[cfg(feature = "profile-fixtures")]
    include_bytes!("builtin/fixture.python.json"),
    #[cfg(feature = "profile-fixtures")]
    include_bytes!("builtin/fixture.second.json"),
    #[cfg(feature = "profile-fixtures")]
    include_bytes!("builtin/fixture.js.json"),
];

/// Maximum number of profiles bound to one application process.
pub const MAX_PROFILES: usize = 16;

/// Selects compiled builtin profiles, validating their combined process binding.
///
/// # Errors
/// Rejects unknown or duplicate IDs, mixed runtimes and overlapping seams.
pub fn select<'a>(
    ids: impl IntoIterator<Item = &'a str>,
) -> Result<Vec<&'static InstrumentationProfile>, &'static str> {
    select_where(ids, |_| Ok(true))
}

/// Validates configured IDs and binds the profiles selected by the deployment catalog.
///
/// # Errors
/// Rejects invalid IDs, incompatible SDK bindings and SDK-only profiles on native targets.
pub fn select_where<'a>(
    ids: impl IntoIterator<Item = &'a str>,
    bind: impl Fn(&str) -> Result<bool, &'static str>,
) -> Result<Vec<&'static InstrumentationProfile>, &'static str> {
    let registry = catalogue()?;
    let mut selected = Vec::new();
    let mut seen = BTreeSet::new();
    for id in ids {
        if !seen.insert(id) || seen.len() > MAX_PROFILES {
            return Err("duplicate or too many builtin instrumentation profiles");
        }
        let profile = registry
            .iter()
            .find(|p| p.id() == id)
            .ok_or("unknown builtin instrumentation profile")?;
        if bind(id)? {
            selected.push(profile);
        }
    }
    super::validate_set(&selected)?;
    selected.sort_by_key(|profile| profile.id());
    Ok(selected)
}

/// Reserved identities, including builtins not selected for this target.
///
/// # Errors
/// Rejects an invalid bundled catalogue.
pub fn contains(id: &str) -> Result<bool, &'static str> {
    Ok(catalogue()?.iter().any(|p| p.id() == id))
}

fn catalogue() -> Result<&'static Vec<InstrumentationProfile>, &'static str> {
    static REGISTRY: OnceLock<Result<Vec<InstrumentationProfile>, Error>> = OnceLock::new();
    REGISTRY
        .get_or_init(|| {
            DOCUMENTS
                .iter()
                .map(|bytes| {
                    let profile = InstrumentationProfile::parse(bytes)?;
                    if profile.origin() != Origin::Builtin {
                        return Err(Error::Invariant("bundled profile origin must be builtin"));
                    }
                    Ok(profile)
                })
                .collect()
        })
        .as_ref()
        .map_err(|_| "invalid bundled instrumentation profile catalogue")
}
