//! Derive Scope membership from current PAP sources and a fixed integration configuration.
use std::collections::{BTreeMap, BTreeSet};

use asc_foundation_types::{ResourceId, Revision};
use asc_policy_cedar::deployment::{self, Placement, StatementTarget};
use asc_policy_cedar::selection::SelectedStatement;
use asc_policy_types::authoring::PolicySource;
use asc_policy_types::binding::SkippedStatement;
use asc_policy_types::policy::{DeploymentBackend, DeploymentSelection, PreparedPolicy};
use asc_policy_types::scope::{PreparedScope, ProcessMatcher, ScopeSelector, ScopeStatus};
use sha2::{Digest, Sha224};
use std::sync::Arc;

use crate::{AutomaticDiagnostic, PapError};

mod diagnostics;
pub(super) use diagnostics::{PlanningDiagnostics, ScopeOutcome};

/// Every Cedar source can contribute a process target or a restriction on another source.
pub fn is_automatic_source(policy: &PreparedPolicy) -> bool {
    matches!(&policy.template, PolicySource::Cedar(_))
}

#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
struct Group {
    backend: DeploymentBackend,
    matcher: ProcessMatcher,
    uid: Option<u32>,
}

impl Group {
    fn matches_target(&self, matcher: &ProcessMatcher, uid: Option<u32>) -> bool {
        self.matcher == *matcher && (uid.is_none() || uid == self.uid)
    }

    fn id(&self) -> Result<ResourceId, PapError> {
        // Include all selection criteria, allowing retries to find the same candidate
        // even if the initial admission failed before any Scope was persisted.
        let key = serde_json::to_vec(&(self.backend, &self.matcher, self.uid))
            .map_err(|_| PapError::Persistence)?;
        let digest = Sha224::digest(key);
        // Credential Scope IDs are DNS labels and must fit within 63 bytes.
        ResourceId::new(format!("auto-{digest:x}"))
            .map_err(|e| PapError::InvalidIdentifier(e.to_string()))
    }
}

pub(super) type AgentMatchers = BTreeMap<String, BTreeSet<ProcessMatcher>>;
type Members = BTreeMap<usize, BTreeSet<String>>;
type Groups = BTreeMap<Group, (Members, BTreeSet<Grant>)>;

pub(super) struct Candidate {
    group: Group,
    bound: Members,
    grants: BTreeSet<Grant>,
}

struct Include {
    backend: DeploymentBackend,
    target: Option<(ProcessMatcher, Option<u32>)>,
    policy: usize,
    statement: String,
}

impl Include {
    fn applies_to(&self, group: &Group) -> bool {
        self.backend == group.backend
            && self
                .target
                .as_ref()
                .is_none_or(|(matcher, uid)| group.matches_target(matcher, *uid))
    }
}

pub(super) struct Derived {
    policies: Arc<Vec<PreparedPolicy>>,
    views: crate::selection::DeploymentViews,
    source_bytes: Vec<usize>,
    includes: Vec<Include>,
    skipped: BTreeMap<usize, Vec<(Group, SkippedStatement)>>,
    pub sources: Vec<(ResourceId, Revision)>,
    pub scopes: BTreeMap<ResourceId, Candidate>,
    pub(super) diagnostics: Vec<AutomaticDiagnostic>,
}

fn file_failure(
    policy: &PreparedPolicy,
    statement_ids: BTreeSet<String>,
    scope: &ResourceId,
    error: PapError,
) -> (AutomaticDiagnostic, PapError) {
    let reason = match &error {
        PapError::InvalidCedar(reason) => reason.clone(),
        other => other.to_string(),
    };
    (
        AutomaticDiagnostic {
            policy_id: policy.policy_id.clone(),
            revision: policy.revision,
            statement_ids,
            backend: DeploymentBackend::ActPlane,
            scope_id: Some(scope.clone()),
            state: "failed".into(),
            reason: Some(reason),
        },
        error,
    )
}

impl Derived {
    fn skipped(&self, group: &Group, index: usize) -> impl Iterator<Item = &SkippedStatement> {
        self.skipped
            .get(&index)
            .into_iter()
            .flatten()
            .filter_map(move |(target, statement)| {
                (group.backend == target.backend
                    && group.matches_target(&target.matcher, target.uid))
                .then_some(statement)
            })
    }

    fn members(&self, scope: &Candidate) -> Members {
        let mut members = scope.bound.clone();
        for rule in &self.includes {
            if rule.applies_to(&scope.group) {
                members
                    .entry(rule.policy)
                    .or_default()
                    .insert(rule.statement.clone());
            }
        }
        members
    }

    fn fragments(
        &self,
        backend: DeploymentBackend,
        index: usize,
        ids: &BTreeSet<String>,
    ) -> BTreeMap<String, String> {
        let Some((_, view)) = self
            .views
            .iter()
            .find(|(selector, _)| selector.backend == backend)
        else {
            return BTreeMap::new();
        };
        let Some((_, rows)) = view.policy(index) else {
            return BTreeMap::new();
        };
        rows.iter()
            .filter_map(|row| {
                let id = &row.source.statement_id;
                match &row.selected {
                    SelectedStatement::Fragment { cedar, .. } if ids.contains(id) => {
                        Some((id.clone(), cedar.clone()))
                    }
                    _ => None,
                }
            })
            .collect()
    }

    fn same_snapshot(
        &self,
        saved: &PreparedPolicy,
        scope: &Candidate,
        index: usize,
        ids: &BTreeSet<String>,
    ) -> bool {
        let policy = &self.policies[index];
        saved.policy_id == policy.policy_id
            && saved.revision == policy.revision
            && saved.deployment.as_ref().is_some_and(|selection| {
                selection.statement_ids == *ids
                    && selection.fragments == self.fragments(scope.group.backend, index, ids)
                    && selection
                        .skipped
                        .iter()
                        .eq(self.skipped(&scope.group, index))
            })
    }

    fn unchanged(&self, old: &PreparedScope, planned: &Candidate) -> bool {
        let members = self.members(planned);
        members.len() == old.policy_snapshots.len()
            && members
                .iter()
                .zip(&old.policy_snapshots)
                .all(|((index, ids), saved)| self.same_snapshot(saved, planned, *index, ids))
    }

    pub(super) fn prepare(&self, id: &ResourceId) -> Result<PreparedScope, PapError> {
        let mut failures = Vec::new();
        self.prepare_scope(id, None, &mut failures)?.ok_or_else(|| {
            failures
                .into_iter()
                .next()
                .map_or(PapError::NotFound, |(_, e)| e)
        })
    }

    fn prepare_scope(
        &self,
        id: &ResourceId,
        serving: Option<&PreparedScope>,
        failures: &mut Vec<(AutomaticDiagnostic, PapError)>,
    ) -> Result<Option<PreparedScope>, PapError> {
        let scope = self.scopes.get(id).ok_or(PapError::NotFound)?;
        let backend = scope.group.backend;
        let validate = self
            .views
            .iter()
            .find(|(selector, _)| selector.backend == backend)
            .and_then(|(selector, _)| selector.validate);
        let previous: BTreeMap<_, _> = serving
            .filter(|s| s.status == ScopeStatus::Active)
            .into_iter()
            .flat_map(|s| &s.policy_snapshots)
            .map(|p| (&p.policy_id, p))
            .collect();
        let mut snapshots = Vec::new();
        let mut bytes = 0;
        for (index, statement_ids) in self.members(scope) {
            let policy = &self.policies[index];
            let mut selection = DeploymentSelection {
                backend,
                fragments: self.fragments(backend, index, &statement_ids),
                skipped: self.skipped(&scope.group, index).cloned().collect(),
                statement_ids,
            };
            let saved = previous.get(&policy.policy_id).copied();
            if let (Some(validate), PolicySource::Cedar(source)) = (validate, &policy.template)
                && !saved.is_some_and(|p| {
                    p.revision == policy.revision && p.deployment.as_ref() == Some(&selection)
                })
            {
                let compiled = deployment::selected_pst(source, &selection)
                    .map_err(|error| error.diagnostic())
                    .and_then(|view| validate(&view).map_err(|error| error.code));
                if let Err(error) = compiled {
                    let reason = format!(
                        "{} revision {}: {error}",
                        policy.policy_id,
                        policy.revision.get()
                    );
                    if backend != DeploymentBackend::ActPlane {
                        return Err(PapError::InvalidCedar(reason));
                    }
                    failures.push(file_failure(
                        policy,
                        selection.statement_ids,
                        id,
                        PapError::InvalidCedar(reason),
                    ));
                    // A backend switch can reject a different projection of the same source.
                    // Only that revision may keep its already admitted selection.
                    let Some(pinned) = saved
                        .filter(|p| p.revision == policy.revision)
                        .and_then(|p| p.deployment.as_ref())
                    else {
                        continue;
                    };
                    selection = pinned.clone();
                }
            }
            // Bound allocation before cloning all source text into a single assignment.
            bytes += self.source_bytes[index];
            if bytes > crate::MAX_SCOPE_BYTES {
                return Err(PapError::InvalidScope(
                    asc_policy_types::ValidationError::new(
                        "policyTemplates",
                        "serialized assignment exceeds 1 MiB",
                    ),
                ));
            }
            let mut policy = policy.clone();
            policy.deployment = Some(selection);
            snapshots.push(policy);
        }
        if snapshots.is_empty() {
            return Ok(None);
        }
        let candidate = PreparedScope {
            scope_id: id.clone(),
            selector: ScopeSelector::Process {
                matcher: scope.group.matcher.clone(),
            },
            policy_snapshots: snapshots,
            owner_uid: scope.group.uid,
            status: ScopeStatus::Active,
        };
        if backend == DeploymentBackend::ActPlane {
            crate::validate_scope_assignment(&candidate)?;
        }
        Ok(Some(candidate))
    }

    // A full Scope may retain admitted selections of the same source revision.
    fn retain_unchanged_files(
        &self,
        scope: &Candidate,
        serving: &PreparedScope,
        error: &asc_policy_types::ValidationError,
        failures: &mut Vec<(AutomaticDiagnostic, PapError)>,
    ) -> Option<PreparedScope> {
        let mut retained = Vec::new();
        let rejected: BTreeSet<_> = failures
            .iter()
            .map(|(row, _)| row.policy_id.clone())
            .collect();
        for (index, statement_ids) in self.members(scope) {
            let policy = &self.policies[index];
            if let Some(saved) = serving.policy_snapshots.iter().find(|saved| {
                saved.policy_id == policy.policy_id && saved.revision == policy.revision
            }) {
                retained.push(saved.clone());
                if self.same_snapshot(saved, scope, index, &statement_ids) {
                    continue;
                }
            }
            if !rejected.contains(&policy.policy_id) {
                failures.push(file_failure(
                    policy,
                    statement_ids,
                    &serving.scope_id,
                    PapError::InvalidScope(error.clone()),
                ));
            }
        }
        (!retained.is_empty()).then(|| PreparedScope {
            scope_id: serving.scope_id.clone(),
            selector: serving.selector.clone(),
            owner_uid: serving.owner_uid,
            status: serving.status,
            policy_snapshots: retained,
        })
    }

    pub(super) fn prepare_publication(
        &self,
        updates: &mut ScopePublication,
        failures: &mut Vec<(AutomaticDiagnostic, PapError)>,
    ) -> Result<(), PapError> {
        // A transfer must admit all destinations together. Keep this failure local to its group.
        if updates
            .keys()
            .filter(|id| self.scopes.contains_key(*id))
            .count()
            > crate::MAX_ACTIVE_SCOPES
        {
            return Err(PapError::Unavailable);
        }
        for (id, update) in updates {
            let Some(planned) = self.scopes.get(id) else {
                continue;
            };
            let active = update
                .expected
                .as_ref()
                .filter(|s| s.status == ScopeStatus::Active);
            if let Some(saved) = active
                && self.unchanged(saved, planned)
            {
                update.candidate = Some(saved.clone());
                continue;
            }
            let mut scope_failures = Vec::new();
            let result = self.prepare_scope(id, active, &mut scope_failures);
            let candidate = match (result, active) {
                (Err(PapError::InvalidScope(error)), Some(saved))
                    if planned.group.backend == DeploymentBackend::ActPlane =>
                {
                    Ok(self.retain_unchanged_files(planned, saved, &error, &mut scope_failures))
                }
                (result, _) => result,
            };
            failures.extend(scope_failures);
            update.candidate = candidate?;
        }
        Ok(())
    }
}

pub(super) fn derive(
    policies: Arc<Vec<PreparedPolicy>>,
    matchers: Result<&AgentMatchers, &String>,
    views: crate::selection::DeploymentViews,
) -> Result<Derived, PapError> {
    let mut diagnostics = Vec::new();
    let mut sources = Vec::new();
    let mut source_bytes = vec![0; policies.len()];
    // Each bound statement creates a group. Other statements can only add rules
    // to groups already established by a backend selector.
    let mut groups = Groups::new();
    let mut skipped = BTreeMap::<_, Vec<_>>::new();
    let mut includes = Vec::new();
    for (index, policy) in policies
        .iter()
        .enumerate()
        .filter(|(_, p)| is_automatic_source(p))
    {
        sources.push((policy.policy_id.clone(), policy.revision));
        source_bytes[index] = serde_json::to_vec(policy)
            .map_err(|_| PapError::Persistence)?
            .len();
        for (selector, view) in &views {
            let Some((parsed, selections)) = view.policy(index) else {
                continue;
            };
            let backend = selector.backend;
            for (rule, row) in parsed.statements().zip(selections) {
                let mut diagnose = |state: &str, reason: String| {
                    diagnostics.push(AutomaticDiagnostic {
                        policy_id: policy.policy_id.clone(),
                        revision: policy.revision,
                        statement_ids: BTreeSet::from([rule.id.clone()]),
                        backend,
                        scope_id: None,
                        state: state.into(),
                        reason: Some(reason),
                    });
                };
                if matches!(row.selected, SelectedStatement::Unrelated) {
                    continue;
                }
                let placement = (selector.place)(rule);
                if let SelectedStatement::Unsupported(reason) = &row.selected {
                    if !matches!(placement, Placement::Ignore) {
                        diagnose("unassigned", reason.clone());
                    }
                    continue;
                }
                let targets = resolve_targets(backend, &placement, matchers);
                if let SelectedStatement::Skipped(code) = row.selected {
                    diagnose("skipped", code.into());
                    if let (Placement::Bind(_), Ok(targets)) = (placement, targets) {
                        for group in targets {
                            skipped.entry(index).or_default().push((
                                group,
                                SkippedStatement {
                                    statement_id: rule.id.clone(),
                                    code: code.into(),
                                },
                            ));
                        }
                    }
                    continue;
                }
                let include = |target| Include {
                    backend,
                    target,
                    policy: index,
                    statement: rule.id.clone(),
                };
                match (placement, targets) {
                    (Placement::Bind(_), Ok(targets)) => {
                        for group in targets {
                            bind_rule(&mut groups, group, index, policy, rule);
                        }
                    }
                    (Placement::Include(None), Ok(_)) => includes.push(include(None)),
                    (Placement::Include(Some(_)), Ok(targets)) => {
                        for group in targets {
                            includes.push(include(Some((group.matcher, group.uid))));
                        }
                    }
                    (_, Err(reason)) => diagnose("unassigned", reason),
                    _ => {}
                }
            }
        }
    }
    Ok(Derived {
        policies,
        views,
        source_bytes,
        includes,
        skipped,
        sources,
        scopes: index_candidates(groups)?,
        diagnostics,
    })
}

fn resolve_targets(
    backend: DeploymentBackend,
    placement: &Placement<'_>,
    matchers: Result<&AgentMatchers, &String>,
) -> Result<Vec<Group>, String> {
    if matches!(placement, Placement::Ignore) {
        return Ok(Vec::new());
    }
    let matchers = matchers.map_err(Clone::clone)?;
    let subject = match placement {
        Placement::Bind(subject) | Placement::Include(Some(subject)) => subject,
        Placement::Unassigned(reason) => return Err(reason.clone()),
        Placement::Include(None) | Placement::Ignore => return Ok(Vec::new()),
    };
    let selectors = matchers.get(&subject.agent_type).ok_or_else(|| {
        format!(
            "no process matcher configured for agentType {}",
            subject.agent_type
        )
    })?;
    Ok(selectors
        .iter()
        .map(|matcher| Group {
            backend,
            matcher: matcher.clone(),
            uid: subject.owner_uid,
        })
        .collect())
}

fn bind_rule(
    groups: &mut Groups,
    group: Group,
    index: usize,
    policy: &PreparedPolicy,
    rule: &StatementTarget,
) {
    let credential = group.backend == DeploymentBackend::Gateway;
    let (members, grants) = groups.entry(group).or_default();
    members.entry(index).or_default().insert(rule.id.clone());
    if credential && let Some(grant) = &rule.credential_rule {
        add_grant(grants, policy, grant.clone());
    }
}

fn index_candidates(groups: Groups) -> Result<BTreeMap<ResourceId, Candidate>, PapError> {
    let mut scopes = BTreeMap::new();
    for (group, (bound, grants)) in groups {
        scopes.insert(
            group.id()?,
            Candidate {
                group,
                bound,
                grants,
            },
        );
    }
    Ok(scopes)
}

/// An exact serving assignment and the desired assignment that replaces it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ScopeUpdate {
    /// Persisted assignment for the publication check, even if its listener was withdrawn.
    pub expected: Option<PreparedScope>,
    /// Next assignment, absent when the source transfers its final grant.
    pub candidate: Option<PreparedScope>,
}

/// Scopes participating in one transfer must change membership together.
pub type ScopePublication = BTreeMap<ResourceId, ScopeUpdate>;

/// Moves each participating serving snapshot into its publication's expected-state check.
pub(super) fn take_publication(
    ids: Vec<ResourceId>,
    current: &mut BTreeMap<ResourceId, PreparedScope>,
) -> ScopePublication {
    ids.into_iter()
        .map(|id| {
            let expected = current.remove(&id);
            (
                id,
                ScopeUpdate {
                    expected,
                    candidate: None,
                },
            )
        })
        .collect()
}

#[derive(Clone, PartialEq, Eq, PartialOrd, Ord)]
enum Grant {
    Rule(ResourceId, String),
    Pair(String),
}

fn add_grant(grants: &mut BTreeSet<Grant>, policy: &PreparedPolicy, rule: String) {
    if let Some(pair) = policy
        .credential_bindings
        .iter()
        .find(|entry| entry.rule_id == rule)
    {
        // Preserve pair membership even when a move renames its source rule.
        grants.insert(Grant::Pair(pair.pair_id.clone()));
    }
    grants.insert(Grant::Rule(policy.policy_id.clone(), rule));
}

fn grants(scope: &PreparedScope) -> Result<BTreeSet<Grant>, PapError> {
    let mut grants = BTreeSet::new();
    for policy in &scope.policy_snapshots {
        let (Some(selected), PolicySource::Cedar(source)) = (&policy.deployment, &policy.template)
        else {
            continue;
        };
        for stmt in
            deployment::statements(source).map_err(|e| PapError::InvalidCedar(e.diagnostic()))?
        {
            if selected.statement_ids.contains(&stmt.id)
                && let Some(rule) = stmt.credential_rule
            {
                add_grant(&mut grants, policy, rule);
            }
        }
    }
    Ok(grants)
}

/// Pair a newly acquired grant with the Scope that lost it. An ordinary unannotated
/// restriction can occur in several Scopes but cannot cause a credential transfer.
pub(super) fn publications(
    current: &BTreeMap<ResourceId, PreparedScope>,
    desired: &Derived,
) -> Result<Vec<Vec<ResourceId>>, PapError> {
    // Ordinary additions and unchanged Scopes are independent singleton publications.
    let mut neighbors: BTreeMap<_, BTreeSet<ResourceId>> = desired
        .scopes
        .keys()
        .cloned()
        .map(|id| (id, BTreeSet::new()))
        .collect();
    let mut gains = BTreeMap::<Grant, Vec<ResourceId>>::new();
    let mut losses = BTreeMap::<Grant, Vec<ResourceId>>::new();
    for id in current
        .keys()
        .chain(desired.scopes.keys())
        .collect::<BTreeSet<_>>()
    {
        let old = current.get(id).filter(|s| {
            s.automatic_backend() == Some(DeploymentBackend::Gateway)
                && s.status == ScopeStatus::Active
        });
        let new = desired.scopes.get(id);
        if old
            .zip(new)
            .is_some_and(|(scope, plan)| desired.unchanged(scope, plan))
        {
            continue;
        }
        let before = old.map(grants).transpose()?.unwrap_or_default();
        let empty = BTreeSet::new();
        let after = new.map_or(&empty, |scope| &scope.grants);
        for grant in after.difference(&before) {
            gains.entry(grant.clone()).or_default().push(id.clone());
        }
        for grant in before.difference(after) {
            losses.entry(grant.clone()).or_default().push(id.clone());
        }
    }
    for (grant, destinations) in gains {
        if let Some(origins) = losses.get(&grant)
            && let Some((first, rest)) = origins.split_first()
        {
            // A star connects the same transfer without allocating an edge for every pair.
            for peer in rest.iter().chain(&destinations) {
                neighbors
                    .entry(first.clone())
                    .or_default()
                    .insert(peer.clone());
                neighbors
                    .entry(peer.clone())
                    .or_default()
                    .insert(first.clone());
            }
        }
    }

    let mut groups = Vec::new();
    while let Some(first) = neighbors.keys().next().cloned() {
        let mut group = Vec::new();
        let mut pending = vec![first];
        while let Some(id) = pending.pop() {
            if let Some(related) = neighbors.remove(&id) {
                pending.extend(related);
                group.push(id);
            }
        }
        groups.push(group);
    }
    Ok(groups)
}

#[cfg(test)]
mod tests;
