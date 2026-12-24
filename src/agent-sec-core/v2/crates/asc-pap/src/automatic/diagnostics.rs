//! Store a planning pass once; expand shared statements only for the requested policy.
use std::collections::{BTreeMap, BTreeSet};

use asc_foundation_types::{ResourceId, Revision};

use super::{Derived, Group, Include, Members};
use crate::{AutomaticDiagnostic, PapError};

pub(crate) enum ScopeOutcome {
    Assigned,
    WaitingForProcess,
    WaitingForCgroup,
    Failed(String),
}

struct ScopeReport {
    id: ResourceId,
    group: Group,
    bound: Members,
    outcome: ScopeOutcome,
}

#[derive(Default)]
pub(crate) struct PlanningDiagnostics {
    policy_indices: BTreeMap<(ResourceId, Revision), usize>,
    scopes: Vec<ScopeReport>,
    includes: Vec<Include>,
    diagnostics: Vec<AutomaticDiagnostic>,
}

impl Derived {
    pub(crate) fn record_file_failures(
        &mut self,
        failures: Vec<(AutomaticDiagnostic, PapError)>,
        retry: Option<&ResourceId>,
    ) -> Option<PapError> {
        let mut retry_error = None;
        for (row, error) in failures {
            if retry.is_some_and(|id| row.scope_id.as_ref() == Some(id)) && retry_error.is_none() {
                retry_error = Some(error);
            }
            self.diagnostics.push(row);
        }
        retry_error
    }

    /// Move the same membership data used for deployment into the completed pass.
    pub(crate) fn into_diagnostics(
        mut self,
        outcomes: Vec<(ResourceId, ScopeOutcome)>,
    ) -> PlanningDiagnostics {
        let policy_indices = self
            .policies
            .iter()
            .enumerate()
            .map(|(index, p)| ((p.policy_id.clone(), p.revision), index))
            .collect();
        let scopes = outcomes
            .into_iter()
            .filter_map(|(id, outcome)| {
                // A transfer may also contain a retired Scope without a desired assignment.
                let scope = self.scopes.remove(&id)?;
                Some(ScopeReport {
                    id,
                    group: scope.group,
                    bound: scope.bound,
                    outcome,
                })
            })
            .collect();
        PlanningDiagnostics {
            policy_indices,
            scopes,
            includes: self.includes,
            diagnostics: self.diagnostics,
        }
    }
}

impl PlanningDiagnostics {
    pub(crate) fn for_policy(
        &self,
        id: &ResourceId,
        revision: Revision,
        container_outcome: impl Fn(&ResourceId) -> ScopeOutcome,
    ) -> Vec<AutomaticDiagnostic> {
        let Some(&index) = self.policy_indices.get(&(id.clone(), revision)) else {
            return Vec::new();
        };
        let mut rows: Vec<_> = self
            .diagnostics
            .iter()
            .filter(|row| row.policy_id == *id && row.revision == revision)
            .cloned()
            .collect();
        let failed_scopes: BTreeSet<_> =
            rows.iter().filter_map(|row| row.scope_id.clone()).collect();
        let includes: Vec<_> = self
            .includes
            .iter()
            .filter(|rule| rule.policy == index)
            .collect();
        for scope in &self.scopes {
            if failed_scopes.contains(&scope.id) {
                continue;
            }
            let mut statement_ids: BTreeSet<_> =
                scope.bound.get(&index).cloned().unwrap_or_default();
            statement_ids.extend(
                includes
                    .iter()
                    .filter(|rule| rule.applies_to(&scope.group))
                    .map(|rule| rule.statement.clone()),
            );
            if statement_ids.is_empty() {
                continue;
            }
            // A running worker can lose or regain observation between planning
            // passes. Never hide a publication or startup failure with a live read.
            let live;
            let outcome = if matches!(
                scope.group.selector,
                asc_policy_types::scope::ScopeSelector::KubernetesContainerCgroup { .. }
            ) && !matches!(scope.outcome, ScopeOutcome::Failed(_))
            {
                live = container_outcome(&scope.id);
                &live
            } else {
                &scope.outcome
            };
            let (state, reason) = match outcome {
                ScopeOutcome::Assigned => ("assigned", None),
                ScopeOutcome::WaitingForCgroup => ("waitingForCgroup", None),
                ScopeOutcome::WaitingForProcess => ("waitingForProcess", None),
                ScopeOutcome::Failed(reason) => ("failed", Some(reason.clone())),
            };
            rows.push(AutomaticDiagnostic {
                policy_id: id.clone(),
                revision,
                statement_ids,
                backend: scope.group.backend,
                scope_id: Some(scope.id.clone()),
                state: state.into(),
                reason,
            });
        }
        rows
    }
}

#[cfg(test)]
mod tests;
