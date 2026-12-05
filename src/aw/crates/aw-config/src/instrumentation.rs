//! Resolve SDK profile IDs using the build's trusted builtin catalogue.

use crate::Error;
use aw_contracts::instrumentation::{builtin, InstrumentationProfile};
use serde::Deserialize;
use serde_json::Value;
use std::{
    collections::{BTreeMap, BTreeSet},
    sync::OnceLock,
};

#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Owner {
    Application,
    Native,
}

#[derive(Deserialize)]
struct Catalog {
    adapters: BTreeMap<String, Owner>,
    tool_clients: BTreeSet<String>,
}

/// Tool-call ownership declared by the adapter catalog for one configured target.
pub struct ToolBoundary {
    owner: Owner,
    clients: &'static BTreeSet<String>,
}

impl ToolBoundary {
    /// Reads shared catalog data without loading framework code into offline configuration.
    ///
    /// # Errors
    /// Rejects an unknown adapter or invalid bundled catalog.
    pub fn for_adapter(adapter: &str) -> Result<Self, Error> {
        static CATALOG: OnceLock<Result<Catalog, serde_json::Error>> = OnceLock::new();
        let catalog = CATALOG
            .get_or_init(|| {
                serde_json::from_str(include_str!("../../aw-adapter/native/tool-boundaries.json"))
            })
            .as_ref()
            .map_err(|_| Error::InvalidSchema)?;
        let owner = *catalog.adapters.get(adapter).ok_or(Error::InvalidSchema)?;
        Ok(Self {
            owner,
            clients: &catalog.tool_clients,
        })
    }

    /// Whether an explicit language client would duplicate this native boundary.
    pub fn owns_client(&self, id: &str) -> bool {
        matches!(self.owner, Owner::Native) && self.clients.contains(id)
    }

    fn bind(&self, id: &str) -> Result<bool, &'static str> {
        if self.owns_client(id) {
            Ok(false)
        } else if matches!(self.owner, Owner::Application) {
            Ok(true)
        } else {
            Err("instrumentation profiles require an SDK application target")
        }
    }
}

/// Returns the profiles to install. Native framework targets keep their own tool hooks.
///
/// # Errors
/// Rejects an unknown or incompatible configured profile binding.
pub fn profiles(
    target: &str,
    agent: &Value,
) -> Result<Vec<&'static InstrumentationProfile>, Error> {
    let Some(ids) = agent["sdk"]["profiles"].as_array() else {
        return Ok(Vec::new());
    };
    let adapter = agent["adapter"].as_str().ok_or(Error::InvalidSchema)?;
    let boundary = ToolBoundary::for_adapter(adapter)?;
    builtin::select_where(
        ids.iter()
            .map(|id| id.as_str().ok_or(Error::InvalidSchema))
            .collect::<Result<Vec<_>, _>>()?,
        |id| boundary.bind(id),
    )
    .map_err(|reason| Error::Invariant {
        path: format!("/spec/agents/{target}/sdk/profiles"),
        reason,
    })
}
