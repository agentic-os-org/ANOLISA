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
    selector: ScopeSelector,
    uid: Option<u32>,
}

impl Group {
    fn matches_target(&self, selector: &ScopeSelector, uid: Option<u32>) -> bool {
        self.selector == *selector && (uid.is_none() || uid == self.uid)
    }

    fn id(&self) -> Result<ResourceId, PapError> {
        // Include all selection criteria, allowing retries to find the same candidate
        // even if the initial admission failed before any Scope was persisted.
        // Keep the byte representation of all pre-existing process groups.
        let key = match &self.selector {
            ScopeSelector::Process { matcher } => {
                serde_json::to_vec(&(self.backend, matcher, self.uid))
            }
            selector => serde_json::to_vec(&(self.backend, selector)),
        }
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
type Skipped = BTreeMap<usize, Vec<(Group, SkippedStatement)>>;

pub(super) struct Candidate {
    group: Group,
    bound: Members,
    grants: BTreeSet<Grant>,
}

struct Include {
    backend: DeploymentBackend,
    target: Option<(ScopeSelector, Option<u32>)>,
    policy: usize,
    statement: String,
}

impl Include {
    fn applies_to(&self, group: &Group) -> bool {
        self.backend == group.backend
            && self
                .target
                .as_ref()
                .is_none_or(|(selector, uid)| group.matches_target(selector, *uid))
    }
}

pub(super) struct Derived {
    policies: Arc<Vec<PreparedPolicy>>,
    views: crate::selection::DeploymentViews,
    source_bytes: Vec<usize>,
    includes: Vec<Include>,
    skipped: Skipped,
    pub sources: Vec<(ResourceId, Revision)>,
    pub scopes: BTreeMap<ResourceId, Candidate>,
    pub container_unavailable: bool,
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
                    && group.matches_target(&target.selector, target.uid))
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

    fn selection(
        &self,
        group: &Group,
        index: usize,
        statement_ids: BTreeSet<String>,
    ) -> DeploymentSelection {
        let mut selection = DeploymentSelection {
            backend: group.backend,
            statement_ids,
            session_ids: BTreeMap::new(),
            fragments: BTreeMap::new(),
            skipped: self.skipped(group, index).cloned().collect(),
        };
        let Some((parsed, rows)) = self
            .views
            .iter()
            .find(|(selector, _)| selector.backend == group.backend)
            .and_then(|(_, view)| view.policy(index))
        else {
            return selection;
        };
        for (rule, row) in parsed.statements().zip(rows) {
            let id = &rule.id;
            if !selection.statement_ids.contains(id) {
                continue;
            }
            if let Ok(Some(subject)) = &rule.subject
                && let Some(session) = subject.session_id()
            {
                selection.session_ids.insert(id.clone(), session.into());
            }
            if let SelectedStatement::Fragment { cedar, .. } = &row.selected {
                selection.fragments.insert(id.clone(), cedar.clone());
            }
        }
        selection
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
                *selection == self.selection(&scope.group, index, ids.clone())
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
            let mut selection = self.selection(&scope.group, index, statement_ids);
            let saved = previous.get(&policy.policy_id).copied();
            if let (Some(validate), PolicySource::Cedar(source)) = (validate, &policy.template)
                && !saved.is_some_and(|p| {
                    p.revision == policy.revision && p.deployment.as_ref() == Some(&selection)
                })
            {
                // Lower each Binding independently. Two sessions may deliberately
                // have different path exclusions on the same cgroup.
                let compiled = deployment::selected_groups(source, &selection)
                    .map_err(|error| (selection.statement_ids.clone(), error.diagnostic()))
                    .and_then(|groups| {
                        groups.iter().try_for_each(|view| {
                            validate(view).map_err(|error| {
                                let ids = view.policies.keys().map(ToString::to_string).collect();
                                (ids, error.code)
                            })
                        })
                    });
                if let Err((failed_ids, error)) = compiled {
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
                        failed_ids,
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
            selector: scope.group.selector.clone(),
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
    discovery: Option<&dyn crate::ScopeDiscovery>,
) -> Result<Derived, PapError> {
    let mut diagnostics = Vec::new();
    let mut sources = Vec::new();
    let mut source_bytes = vec![0; policies.len()];
    // Each bound statement creates a group. Other statements can only add rules
    // to groups already established by a backend selector.
    let mut groups = Groups::new();
    // A single pass must not see different target identities for siblings.
    let container = std::cell::OnceCell::new();
    let mut container_unavailable = false;
    let mut skipped = Skipped::new();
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
                let targets = resolve_targets(backend, &placement, matchers, || {
                    container.get_or_init(|| {
                        discovery
                            .ok_or(PapError::Unavailable)?
                            .configured_container()
                    })
                });
                if let SelectedStatement::Skipped(code) = row.selected {
                    diagnose("skipped", code.into());
                    if let (Placement::Bind(_), Ok(targets)) = (placement, targets) {
                        record_skipped(&mut skipped, targets, index, rule, code);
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
                            includes.push(include(Some((group.selector, group.uid))));
                        }
                    }
                    (_, Err(TargetError::Unassigned(reason))) => diagnose("unassigned", reason),
                    (_, Err(TargetError::ContainerUnavailable)) => {
                        container_unavailable = true;
                        diagnose(
                            "failed",
                            "Kubernetes container configuration unavailable".into(),
                        );
                    }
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
        container_unavailable,
        diagnostics,
    })
}

enum TargetError {
    Unassigned(String),
    ContainerUnavailable,
}

fn resolve_targets<'a>(
    backend: DeploymentBackend,
    placement: &Placement<'_>,
    matchers: Result<&AgentMatchers, &String>,
    configured_container: impl FnOnce() -> &'a Result<ScopeSelector, PapError>,
) -> Result<Vec<Group>, TargetError> {
    use TargetError::Unassigned;
    use asc_policy_cedar::deployment::SubjectSelector;
    let subject = match placement {
        Placement::Bind(subject) | Placement::Include(Some(subject)) => subject,
        Placement::Unassigned(reason) => return Err(Unassigned(reason.clone())),
        Placement::Include(None) | Placement::Ignore => return Ok(Vec::new()),
    };
    let selector = match subject {
        SubjectSelector::Process {
            agent_type,
            owner_uid,
        } => {
            let selectors = matchers
                .map_err(|error| Unassigned(error.clone()))?
                .get(agent_type)
                .ok_or_else(|| {
                    Unassigned(format!(
                        "no process matcher configured for agentType {agent_type}"
                    ))
                })?;
            return Ok(selectors
                .iter()
                .map(|matcher| Group {
                    backend,
                    selector: ScopeSelector::Process {
                        matcher: matcher.clone(),
                    },
                    uid: *owner_uid,
                })
                .collect());
        }
        _ if backend != DeploymentBackend::ActPlane => {
            return Err(Unassigned(
                "cgroup targets require AgentSight file protection".into(),
            ));
        }
        SubjectSelector::CgroupId { cgroup_id, .. } => ScopeSelector::CgroupId {
            cgroup_id: *cgroup_id,
        },
        SubjectSelector::Kubernetes { .. } => {
            let configured = match configured_container() {
                Ok(selector) => selector,
                Err(PapError::NotFound) => {
                    return Err(Unassigned("Kubernetes discovery is not configured".into()));
                }
                Err(_) => return Err(TargetError::ContainerUnavailable),
            };
            if !subject.matches_cgroup(configured) {
                return Err(Unassigned(
                    "Kubernetes selector is outside the configured Pod or container".into(),
                ));
            }
            configured.clone()
        }
    };
    Ok(vec![Group {
        backend,
        selector,
        uid: None,
    }])
}

fn record_skipped(
    skipped: &mut Skipped,
    targets: Vec<Group>,
    index: usize,
    rule: &StatementTarget,
    code: &str,
) {
    for group in targets {
        skipped.entry(index).or_default().push((
            group,
            SkippedStatement {
                statement_id: rule.id.clone(),
                code: code.into(),
                session_id: rule
                    .subject
                    .as_ref()
                    .ok()
                    .and_then(Option::as_ref)
                    .and_then(|subject| subject.session_id())
                    .map(str::to_owned),
            },
        ));
    }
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
