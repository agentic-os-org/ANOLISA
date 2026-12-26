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

    /// Check pinned cutpoints against the clients reserved by the native adapter.
    ///
    /// # Errors
    /// Rejects a renamed client seam or an invalid bundled catalogue.
    pub fn validate_custom(&self, profile: &InstrumentationProfile) -> Result<(), &'static str> {
        if self.is_native() {
            for id in self.clients {
                for client in builtin::select([id.as_str()])? {
                    if client.runtime() == profile.runtime()
                        && (client
                            .package()
                            .name()
                            .eq_ignore_ascii_case(profile.package().name())
                            || client.targets().iter().any(|owned| {
                                profile.targets().iter().any(|t| {
                                    t.module() == owned.module() && t.qualname() == owned.qualname()
                                })
                            }))
                    {
                        return Err("custom profile overlaps a native client");
                    }
                }
            }
        }
        Ok(())
    }

    /// A native adapter retains its framework and client tool boundaries.
    pub fn is_native(&self) -> bool {
        matches!(self.owner, Owner::Native)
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

/// Validates profile declarations and selects builtins without opening custom files.
///
/// # Errors
/// Rejects an unknown or incompatible configured profile binding.
pub fn profiles(
    target: &str,
    agent: &Value,
) -> Result<Vec<&'static InstrumentationProfile>, Error> {
    if let Some(files) = agent["sdk"]["profile_files"].as_array() {
        ToolBoundary::for_adapter(agent["adapter"].as_str().ok_or(Error::InvalidSchema)?)?;
        let mut paths = BTreeSet::new();
        let mut digests = BTreeSet::new();
        let ids = agent["sdk"]["profiles"].as_array().map_or(0, Vec::len);
        let reason = if files.len() + ids > builtin::MAX_PROFILES {
            Some("too many instrumentation profiles")
        } else if !files.iter().all(|file| {
            paths.insert(file["path"].as_str()) && digests.insert(file["sha256"].as_str())
        }) {
            Some("duplicate instrumentation profile path or digest")
        } else {
            None
        };
        if let Some(reason) = reason {
            return Err(Error::Invariant {
                path: format!("/spec/agents/{target}/sdk/profile_files"),
                reason,
            });
        }
    }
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
