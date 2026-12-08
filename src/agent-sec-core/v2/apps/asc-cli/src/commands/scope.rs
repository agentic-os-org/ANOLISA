//! Read-only queries for system-owned Scopes.
use super::common::{Page, encode, resource_id};
use crate::InputError;
use asc_daemon_protocol::method::{POLICY_SCOPES_GET, POLICY_SCOPES_LIST};
use asc_daemon_protocol::{DaemonRequest, ResourceParams};
use asc_foundation_types::ResourceId;
use clap::{Args, Subcommand};

#[derive(Debug, Subcommand)]
pub(crate) enum ScopeCommand {
    /// Read a Scope and its lifecycle status.
    Get(ScopeId),
    /// List system-created Scopes.
    List(Page),
}
#[derive(Debug, Args)]
pub(crate) struct ScopeId {
    #[arg(long, value_parser = resource_id)]
    scope_id: ResourceId,
}
impl ScopeCommand {
    pub(super) fn request(&self) -> Result<DaemonRequest, InputError> {
        match self {
            Self::Get(input) => encode(
                POLICY_SCOPES_GET,
                &ResourceParams {
                    id: input.scope_id.clone(),
                },
            ),
            Self::List(page) => encode(POLICY_SCOPES_LIST, &page.params()),
        }
    }
}
