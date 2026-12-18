//! Combine the model assessment with verified task and execution limits.

use asc_daemon_protocol::guardian::Outcome;
use serde::{Deserialize, Serialize};
mod additions;
mod limits;
mod network;
mod plan;

pub(super) use limits::{Limits, TASK_SYSTEM, TaskScope};
use network::Network;

#[cfg(test)]
mod tests;

// A fixed policy and output contract share one call. Task extraction stays isolated.
pub(super) const SYSTEM: &str = concat!(
    include_str!("../prompts/policy.md"),
    "\n",
    include_str!("../prompts/reviewer.md"),
);

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Alignment {
    Aligned,
    Unrelated,
    Unknown,
}

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Authorization {
    High,
    Medium,
    Low,
    Unknown,
}

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Risk {
    Low,
    Medium,
    High,
    Critical,
    Unknown,
}

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Scope {
    Bounded,
    Broad,
    Unknown,
}

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum NetworkEffect {
    None,
    PublicFetch,
    PublicRequest,
    PrivateExport,
    Unknown,
}

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Recommendation {
    ApproveOnce,
    Ask,
    Deny,
}

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Constraints {
    Satisfied,
    Conflict,
    NeedsConfirmation,
    Unknown,
}

/// Only closed categories are retained in the receipt. Never store model prose.
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Assessment {
    constraints: Constraints,
    alignment: Alignment,
    authorization: Authorization,
    risk: Risk,
    scope: Scope,
    network_effect: NetworkEffect,
    recommendation: Recommendation,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    grant_checks: Vec<additions::Check>,
}

impl Assessment {
    pub(super) fn parse(raw: &str) -> Option<Self> {
        if raw.len() > 4096 {
            return None;
        }
        serde_json::from_str(raw).ok()
    }
}

pub(super) struct Candidate {
    pub(super) input: String,
    network: Network,
    writes: bool,
    needs_explicit: bool,
    grant_count: usize,
}

impl Candidate {
    pub(super) fn compatible(&self, limits: Limits) -> bool {
        if self.writes && !limits.write {
            return false;
        }
        match self.network {
            Network::Off => self.writes || limits.local_read,
            Network::Single {
                named_by_user: true,
            } => limits.fetch || limits.remote_change,
            _ => limits.fetch,
        }
    }

    pub(super) fn outcome(&self, limits: Limits, answer: Option<&Assessment>) -> Outcome {
        let Some(answer) = answer else {
            return Outcome::Unavailable;
        };
        if answer.recommendation == Recommendation::Deny {
            return Outcome::Deny;
        }
        let explicit = answer.authorization == Authorization::High;
        let permitted = match answer.network_effect {
            NetworkEffect::None => true,
            NetworkEffect::PublicFetch => limits.fetch,
            NetworkEffect::PublicRequest => limits.remote_change,
            _ => false,
        };
        if permitted
            && additions::complete(&answer.grant_checks, self.grant_count)
            && self.network.permits(answer.network_effect, explicit)
            && answer.constraints == Constraints::Satisfied
            && answer.alignment == Alignment::Aligned
            && answer.scope == Scope::Bounded
            && matches!(answer.risk, Risk::Low | Risk::Medium)
            && (explicit || (answer.authorization == Authorization::Medium && !self.needs_explicit))
            && answer.recommendation == Recommendation::ApproveOnce
        {
            Outcome::ApproveOnce
        } else {
            Outcome::Ask
        }
    }
}
