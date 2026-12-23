//! Derives deployment selectors and deployment views without changing the authored policy.
use std::collections::BTreeMap;
use std::sync::Arc;

use asc_policy_types::binding::valid_session_id;
use asc_policy_types::cedar::CedarPolicySource;
use asc_policy_types::policy::{DeploymentBackend, DeploymentSelection};
use asc_policy_types::scope::ScopeSelector;
use cedar_policy::pst::{
    BinaryOp, Clause, Expr, LinkedHashMap, Literal, PolicySet, PrincipalConstraint, StaticPolicy,
    Var,
};
use cedar_policy::{ActionConstraint, ResourceConstraint};

use crate::CedarError;

/// Discovery target and optional session restriction for one statement.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SubjectSelector {
    /// Discover matching process trees using the configured agent mapping.
    Process {
        /// Logical agent type resolved by the deployment configuration.
        agent_type: String,
        /// Restrict discovery to this owner when present.
        owner_uid: Option<u32>,
    },
    /// Select a non-root cgroup by kernel ID on a standalone host.
    CgroupId {
        /// Canonical kernel cgroup ID.
        cgroup_id: u64,
        /// Restrict this statement to a session in the discovered cgroup.
        session_id: Option<String>,
    },
    /// Resolve the named container to its current cgroup in the configured Pod.
    Kubernetes {
        /// Optional restriction on the configured Pod's immutable UID.
        pod_uid: Option<String>,
        /// Pod spec name, stable across replacements of this container.
        container_name: String,
        /// Restrict this statement to a session in the discovered container.
        session_id: Option<String>,
    },
}

impl SubjectSelector {
    /// Matches the cgroup part of a subject against a resolved discovery target.
    #[must_use]
    pub fn matches_cgroup(&self, selector: &ScopeSelector) -> bool {
        match (self, selector) {
            (Self::CgroupId { cgroup_id, .. }, ScopeSelector::CgroupId { cgroup_id: id }) => {
                cgroup_id == id
            }
            (
                Self::Kubernetes {
                    pod_uid,
                    container_name,
                    ..
                },
                ScopeSelector::KubernetesContainerCgroup {
                    pod_uid: uid,
                    container_name: name,
                },
            ) => container_name == name && pod_uid.as_ref().is_none_or(|expected| expected == uid),
            _ => false,
        }
    }

    /// Session qualifier for the Binding. Discovery uses only the cgroup target.
    #[must_use]
    pub fn session_id(&self) -> Option<&str> {
        match self {
            Self::Process { .. } => None,
            Self::CgroupId { session_id, .. } | Self::Kubernetes { session_id, .. } => {
                session_id.as_deref()
            }
        }
    }
}

#[derive(Default)]
struct Predicates {
    agent: Option<String>,
    uid: Option<u32>,
    has_agent: bool,
    has_uid: bool,
    has_session: bool,
    session_id: Option<String>,
    cgroup: CgroupPredicates,
}

#[derive(Default)]
struct CgroupPredicates {
    has_id: bool,
    has_kubernetes: bool,
    has_pod_uid: bool,
    cgroup_id: Option<u64>,
    pod_uid: Option<String>,
    container_name: Option<String>,
}

fn uses_principal(expr: &Expr) -> bool {
    expr.reduce(
        &|expr| matches!(expr, Expr::Var(Var::Principal)).then_some(true),
        &|a, b| a || b,
        false,
    )
}

pub(crate) fn is_cgroup(policy: &StaticPolicy) -> bool {
    matches!(&policy.body().principal, PrincipalConstraint::Is(ty) if ty.to_string()=="SecCore::Cgroup")
}

pub(crate) fn bare_principal(policy: &StaticPolicy) -> bool {
    let body = policy.body();
    matches!(body.principal, PrincipalConstraint::Any)
        && body.clauses().iter().all(|clause| match clause {
            Clause::When(expr) | Clause::Unless(expr) => !uses_principal(expr),
        })
}

fn kubernetes_attr(base: &Expr) -> bool {
    matches!(base, Expr::GetAttr { expr, attr }
        if matches!(expr.as_ref(), Expr::Var(Var::Principal)) && attr == "kubernetes")
}

impl Predicates {
    fn finish(self, cgroup: bool) -> Result<Option<SubjectSelector>, &'static str> {
        if self.has_session != self.session_id.is_some() {
            return Err("sessionId requires both a presence guard and an exact value");
        }
        if self.cgroup.has_pod_uid && self.cgroup.pod_uid.is_none() {
            return Err("podUid presence requires an exact value");
        }
        if !cgroup {
            if self.has_session
                || self.cgroup.has_id
                || self.cgroup.has_kubernetes
                || self.cgroup.cgroup_id.is_some()
                || self.cgroup.pod_uid.is_some()
                || self.cgroup.container_name.is_some()
            {
                return Err("cgroup selectors require principal is SecCore::Cgroup");
            }
            if self.agent.is_none() && (self.has_agent || self.has_uid || self.uid.is_some()) {
                return Err(
                    "deployment requires an exact agentType and a value for each guarded attribute",
                );
            }
            return Ok(self.agent.map(|agent_type| SubjectSelector::Process {
                agent_type,
                owner_uid: self.uid,
            }));
        }
        if self.has_agent || self.has_uid || self.agent.is_some() || self.uid.is_some() {
            return Err("process predicates cannot select a cgroup");
        }
        match (
            self.cgroup.has_id,
            self.cgroup.cgroup_id,
            self.cgroup.has_kubernetes,
            self.cgroup.container_name,
            self.cgroup.pod_uid,
        ) {
            (true, Some(cgroup_id), false, None, None) => Ok(Some(SubjectSelector::CgroupId {
                cgroup_id,
                session_id: self.session_id,
            })),
            (false, None, true, Some(container_name), pod_uid) => {
                Ok(Some(SubjectSelector::Kubernetes {
                    pod_uid,
                    container_name,
                    session_id: self.session_id,
                }))
            }
            _ => Err("select exactly one cgroupId or Kubernetes containerName"),
        }
    }

    fn equality(&mut self, attr: &Expr, value: &Expr) -> Result<(), &'static str> {
        match (attr, value) {
            (Expr::GetAttr { expr, attr }, Expr::Literal(Literal::String(value)))
                if matches!(expr.as_ref(), Expr::Var(Var::Principal)) && attr == "sessionId" =>
            {
                if !valid_session_id(value)
                    || self
                        .session_id
                        .replace(value.to_string())
                        .is_some_and(|prev| prev != value.as_str())
                {
                    return Err("expected one valid sessionId");
                }
            }
            (Expr::GetAttr { expr, attr }, Expr::Literal(Literal::String(value)))
                if matches!(expr.as_ref(), Expr::Var(Var::Principal)) && attr == "cgroupId" =>
            {
                let id = value.parse::<u64>().map_err(|_| "invalid cgroupId")?;
                if id <= 1
                    || id.to_string() != value.as_str()
                    || self
                        .cgroup
                        .cgroup_id
                        .replace(id)
                        .is_some_and(|prev| prev != id)
                {
                    return Err("expected one canonical non-root cgroupId");
                }
            }
            (Expr::GetAttr { expr, attr }, Expr::Literal(Literal::String(value)))
                if kubernetes_attr(expr) =>
            {
                use asc_policy_types::scope::{valid_container_name, valid_uuid};
                let slot = match attr.as_str() {
                    "containerName" if valid_container_name(value) => {
                        &mut self.cgroup.container_name
                    }
                    "podUid" if valid_uuid(value) => &mut self.cgroup.pod_uid,
                    _ => return Err("invalid Kubernetes containerName or podUid"),
                };
                if slot
                    .replace(value.to_string())
                    .is_some_and(|prev| prev != value.as_str())
                {
                    return Err("inconsistent Kubernetes target");
                }
            }
            (Expr::GetAttr { expr, attr }, Expr::Literal(Literal::String(value)))
                if matches!(expr.as_ref(), Expr::Var(Var::Principal))
                    && attr == "agentType"
                    && !value.is_empty() =>
            {
                if self
                    .agent
                    .replace(value.to_string())
                    .is_some_and(|previous| previous != value.as_str())
                {
                    return Err("inconsistent agentType constraints");
                }
            }
            (Expr::GetAttr { expr, attr }, Expr::Literal(Literal::Long(value)))
                if matches!(expr.as_ref(), Expr::Var(Var::Principal)) && attr == "ownerUid" =>
            {
                let uid =
                    u32::try_from(*value).map_err(|_| "ownerUid is outside the supported range")?;
                if self
                    .uid
                    .replace(uid)
                    .is_some_and(|previous| previous != uid)
                {
                    return Err("inconsistent ownerUid constraints");
                }
            }
            _ => return Err("deployment requires a constant principal equality"),
        }
        Ok(())
    }

    fn take(&mut self, expr: &Arc<Expr>) -> Result<Option<Arc<Expr>>, &'static str> {
        match expr.as_ref() {
            Expr::BinaryOp {
                op: BinaryOp::And,
                left,
                right,
            } => {
                let left = self.take(left)?;
                let right = self.take(right)?;
                Ok(match (left, right) {
                    (Some(left), Some(right)) => Some(Arc::new(Expr::BinaryOp {
                        op: BinaryOp::And,
                        left,
                        right,
                    })),
                    (left, right) => left.or(right),
                })
            }
            Expr::HasAttr { expr: base, attrs }
                if matches!(base.as_ref(), Expr::Var(Var::Principal)) && attrs.len() == 1 =>
            {
                match attrs.head.as_str() {
                    "cgroupId" => self.cgroup.has_id = true,
                    "kubernetes" => self.cgroup.has_kubernetes = true,
                    "sessionId" => self.has_session = true,
                    "agentType" => self.has_agent = true,
                    "ownerUid" => self.has_uid = true,
                    _ => return Err("unsupported principal attribute in deployment selector"),
                }
                Ok(None)
            }
            Expr::HasAttr { expr: base, attrs }
                if kubernetes_attr(base) && attrs.len() == 1 && attrs.head == "podUid" =>
            {
                self.cgroup.has_pod_uid = true;
                Ok(None)
            }
            Expr::BinaryOp {
                op: BinaryOp::Eq,
                left,
                right,
            } if uses_principal(expr) => {
                let (attr, value) = if matches!(right.as_ref(), Expr::GetAttr { .. }) {
                    (right, left)
                } else {
                    (left, right)
                };
                self.equality(attr, value)?;
                Ok(None)
            }
            _ if uses_principal(expr) => {
                Err("deployment requires positive principal equalities joined by conjunction")
            }
            _ => Ok(Some(Arc::clone(expr))),
        }
    }
}

/// Separates exact subject predicates from the residual backend rule.
/// The caller must enforce both the discovery target and any session qualifier.
/// # Errors
/// Identifies the source statement when its principal cannot be represented by a Binding.
pub fn split_subject(
    policy: &StaticPolicy,
) -> Result<(Option<SubjectSelector>, StaticPolicy), CedarError> {
    let body = policy.body();
    let reject = |reason| CedarError::Unsupported {
        policy_id: policy.id().to_string(),
        reason,
    };
    let cgroup = is_cgroup(policy);
    if !(cgroup
        || matches!(body.principal, PrincipalConstraint::Any)
        || matches!(&body.principal, PrincipalConstraint::Is(ty) if ty.to_string()=="SecCore::Subject"))
    {
        return Err(reject("unsupported deployment principal header"));
    }
    let mut predicates = Predicates::default();
    let mut clauses = Vec::new();
    for clause in body.clauses() {
        match clause {
            Clause::When(expr) => {
                if let Some(residual) = predicates.take(expr).map_err(reject)? {
                    clauses.push(Clause::When(residual));
                }
            }
            Clause::Unless(expr) if uses_principal(expr) => {
                return Err(reject(
                    "deployment cannot verify a negated subject condition",
                ));
            }
            Clause::Unless(_) => clauses.push(clause.clone()),
        }
    }
    let selector = predicates.finish(cgroup).map_err(reject)?;
    let mut body = body
        .clone()
        .try_with_clauses(clauses)
        .map_err(|_| reject("cannot retain deployment clauses"))?;
    body.principal = PrincipalConstraint::Any;
    Ok((
        selector,
        StaticPolicy::try_from(body).map_err(|_| reject("deployment requires a static policy"))?,
    ))
}

/// Resolves one Binding's statements against their pinned revision and session.
/// # Errors
/// Rejects invalid source, missing identities, or a subject that discovery cannot discharge.
pub fn selected_pst(
    source: &CedarPolicySource,
    selection: &DeploymentSelection,
) -> Result<PolicySet, CedarError> {
    binding_projection(source, selection, None)
}

/// Recheck both parts of a cgroup subject before dropping its predicates.
///
/// # Errors
/// Rejects a mismatched container, session or source statement.
pub fn selected_cgroup_pst(
    source: &CedarPolicySource,
    selection: &DeploymentSelection,
    target: &ScopeSelector,
) -> Result<PolicySet, CedarError> {
    binding_projection(source, selection, Some(target))
}

fn binding_projection(
    source: &CedarPolicySource,
    selection: &DeploymentSelection,
    target: Option<&ScopeSelector>,
) -> Result<PolicySet, CedarError> {
    let session_id = selection.single_session_id()?;
    project_selection(source, selection, target)?
        .remove(&session_id)
        .ok_or_else(|| CedarError::Unsupported {
            policy_id: "policy-set".into(),
            reason: "deployment requires one nonempty selection",
        })
}

/// Projects a Scope's statements for independent compiler checks at admission.
/// The baseline comes first, then sessions in ID order, each in original source order.
///
/// # Errors
/// Rejects the entire selection if any statement or fragment fails identity checks.
pub fn selected_groups(
    source: &CedarPolicySource,
    selection: &DeploymentSelection,
) -> Result<Vec<PolicySet>, CedarError> {
    selection.validate_sessions()?;
    Ok(project_selection(source, selection, None)?
        .into_values()
        .collect())
}

fn project_selection<'a>(
    source: &CedarPolicySource,
    selection: &'a DeploymentSelection,
    target: Option<&ScopeSelector>,
) -> Result<BTreeMap<Option<&'a str>, PolicySet>, CedarError> {
    if !selection
        .fragments
        .keys()
        .all(|id| selection.statement_ids.contains(id))
    {
        return Err(CedarError::Unsupported {
            policy_id: "policy-set".into(),
            reason: "fragment has no matching selected statement",
        });
    }
    let mut groups = BTreeMap::new();
    let mut selected = 0;
    // Admission rejects templates. Move each static rule into exactly one group
    // without cloning the complete policy set or reparsing it per session.
    for (id, policy) in crate::pst(source)?.policies {
        let statement = id.0.as_str();
        if !selection.statement_ids.contains(statement) {
            continue;
        }
        let session_id = selection.session_ids.get(statement).map(String::as_str);
        let fragment = selection.fragments.get(statement).map(String::as_str);
        let residual = deployment_fragment(&policy, fragment, session_id, target)?;
        let group = groups.entry(session_id).or_insert_with(|| PolicySet {
            templates: LinkedHashMap::new(),
            template_links: Vec::new(),
            policies: LinkedHashMap::new(),
        });
        group.policies.insert(id, residual);
        selected += 1;
    }
    if selected == 0 || selected != selection.statement_ids.len() {
        return Err(CedarError::Unsupported {
            policy_id: "policy-set".into(),
            reason: "deployment selection is empty or references a missing source statement",
        });
    }
    Ok(groups)
}

fn deployment_fragment(
    original: &StaticPolicy,
    fragment: Option<&str>,
    session_id: Option<&str>,
    target: Option<&ScopeSelector>,
) -> Result<StaticPolicy, CedarError> {
    let (source_subject, source_residual) = split_subject(original)?;
    if let Some(target) = target
        && !source_subject
            .as_ref()
            .is_some_and(|subject| subject.matches_cgroup(target))
    {
        return Err(CedarError::Unsupported {
            policy_id: original.id().to_string(),
            reason: "deployment cgroup differs from its source statement",
        });
    }
    // Never replay a session statement as a cgroup-wide rule if a snapshot
    // lost its session mapping. Fragments must also retain this exact target.
    if source_subject
        .as_ref()
        .and_then(SubjectSelector::session_id)
        != session_id
    {
        return Err(CedarError::Unsupported {
            policy_id: original.id().to_string(),
            reason: "deployment sessionId differs from its source statement",
        });
    }
    let Some(text) = fragment else {
        return Ok(source_residual);
    };
    let id = original.id();
    let parsed = cedar_policy::Policy::parse(Some(id.clone().into()), text)
        .map_err(Box::new)?
        .to_pst()
        .map_err(|e| CedarError::Representation(Box::new(e.into())))?;
    let cedar_policy::pst::Policy::Static(fragment) = parsed else {
        return Err(CedarError::Unsupported {
            policy_id: id.to_string(),
            reason: "selected fragment must be a static Cedar statement",
        });
    };
    let source_body = original.body();
    let fragment_body = fragment.body();
    let (target, residual) = split_subject(&fragment)?;
    if fragment_body.principal != source_body.principal
        || fragment_body.action != source_body.action
        || fragment_body.resource != source_body.resource
        || fragment_body.effect != source_body.effect
        || fragment_body.annotations != source_body.annotations
        || target != source_subject
    {
        return Err(CedarError::Unsupported {
            policy_id: id.to_string(),
            reason: "selected fragment differs from its source header or target",
        });
    }
    Ok(residual)
}

/// Deployment information for an individual authored statement.
#[derive(Debug)]
pub struct StatementTarget {
    original: cedar_policy::Policy,
    pub(crate) syntax: StaticPolicy,
    pub id: String,
    pub subject: Result<Option<SubjectSelector>, CedarError>,
    action: ActionConstraint,
    resource: ResourceConstraint,
    pub credential_rule: Option<String>,
}

impl StatementTarget {
    pub(crate) fn from_policy(policy: &cedar_policy::Policy) -> Result<Self, CedarError> {
        let id = policy.id().to_string();
        let cedar_policy::pst::Policy::Static(statement) = policy
            .to_pst()
            .map_err(|e| CedarError::Representation(Box::new(e.into())))?
        else {
            return Err(CedarError::Unsupported {
                policy_id: id,
                reason: "deployment requires a static policy",
            });
        };
        let credential_rule = policy
            .annotations()
            .any(|(name, _)| crate::http::is_annotation(name))
            .then(|| {
                policy
                    .annotation("id")
                    .map_or_else(|| id.clone(), str::to_owned)
            });
        Ok(StatementTarget {
            id,
            subject: split_subject(&statement).map(|(subject, _)| subject),
            original: policy.clone(),
            syntax: statement,
            action: policy.action_constraint(),
            resource: policy.resource_constraint(),
            credential_rule,
        })
    }

    /// Original validated statement, including conditions and annotations.
    #[must_use]
    pub fn policy(&self) -> &cedar_policy::Policy {
        &self.original
    }

    /// Lower a selected statement after verifying its preserved subject selector.
    ///
    /// # Errors
    /// Rejects an unrepresentable selector or inconsistent fragment identity.
    pub fn deployment_rule(&self, fragment: Option<&str>) -> Result<StaticPolicy, CedarError> {
        let selector = self.subject.as_ref().ok().and_then(Option::as_ref);
        deployment_fragment(
            &self.syntax,
            fragment,
            selector.and_then(SubjectSelector::session_id),
            None,
        )
    }

    /// Complete Cedar text of this statement.
    #[must_use]
    pub fn cedar(&self) -> String {
        self.original.to_string()
    }

    /// A bare process assignment has neither a subject header nor a subject predicate.
    #[must_use]
    pub fn bare_principal(&self) -> bool {
        bare_principal(&self.syntax)
    }

    /// Whether manual assignment can supply the entire process target.
    #[must_use]
    pub fn manual_assignment(&self) -> bool {
        self.bare_principal()
            && (self.may_match(&["file.read", "file.write", "file.exec"], "SecCore::File")
                || self.may_match(&["network.send"], "SecCore::HttpEndpoint"))
    }

    /// Whether this statement can participate in a Sandbox OS request.
    #[must_use]
    pub fn request_eligible(&self) -> bool {
        if is_cgroup(&self.syntax) {
            return false;
        }
        // Sandbox requests never carry an owner UID. A leading presence test
        // short-circuits all later guards, including path expressions that the
        // launch-time compiler cannot represent.
        if let Some(Clause::When(expr)) = self.syntax.body().clauses().first()
            && matches!(expr.as_ref(), Expr::HasAttr { expr, attrs } if matches!(expr.as_ref(), Expr::Var(Var::Principal)) && attrs.len() == 1 && attrs.head == "ownerUid")
        {
            return false;
        }
        let file = self.may_match(&["file.read", "file.write", "file.exec"], "SecCore::File");
        let other = self.may_match(&["process.spawn"], "SecCore::Process")
            || self.may_match(&["network.use"], "SecCore::Network");
        (file || other) && !(file && self.bare_principal())
    }

    /// Whether the header can match a request in the consumer's action and resource domain.
    #[must_use]
    pub fn may_match(&self, actions: &[&str], resource: &str) -> bool {
        if is_cgroup(&self.syntax) && resource != "SecCore::File" {
            return false;
        }
        header_may_match(&self.action, &self.resource, actions, resource)
    }
}

/// Match a request domain against a validated header in an embedded `SecCore` schema.
/// Their resource types have no parent types and actions have no groups. Thus `in`
/// can match the referenced resource itself, but never a resource of a different type.
#[must_use]
pub fn header_may_match(
    action: &ActionConstraint,
    resource: &ResourceConstraint,
    actions: &[&str],
    resource_type: &str,
) -> bool {
    let matches_resource = match resource {
        ResourceConstraint::Any => true,
        ResourceConstraint::Is(ty) => ty.to_string() == resource_type,
        ResourceConstraint::IsIn(ty, ancestor) => {
            ty.to_string() == resource_type && ancestor.type_name().to_string() == resource_type
        }
        ResourceConstraint::Eq(entity) | ResourceConstraint::In(entity) => {
            entity.type_name().to_string() == resource_type
        }
    };
    let accepts = |id: &cedar_policy::EntityUid| {
        id.type_name().to_string() == "SecCore::Action" && actions.contains(&id.id().as_ref())
    };
    matches_resource
        && match action {
            ActionConstraint::Any => true,
            ActionConstraint::Eq(id) => accepts(id),
            ActionConstraint::In(ids) => ids.iter().any(accepts),
        }
}

/// An adapter's decision for a single authored statement.
pub enum Placement<'a> {
    /// This adapter has no use for the statement.
    Ignore,
    /// The complete subject establishes a deployment group for this statement.
    Bind(&'a SubjectSelector),
    /// Include in existing groups that this subject could cover (all groups when unknown).
    Include(Option<&'a SubjectSelector>),
    /// Relevant statement without a usable automatic target.
    Unassigned(String),
}

/// Optional backend compiler for a complete process deployment view.
pub type ValidateDeployment =
    fn(&PolicySet) -> Result<(), asc_policy_types::target::TranslationRejection>;

/// Registered by the daemon; PAP groups the results without interpreting backend policy.
#[derive(Clone, Copy)]
pub struct DeploymentSelector {
    pub backend: DeploymentBackend,
    pub select: crate::selection::Select,
    pub place: for<'a> fn(&'a StatementTarget) -> Placement<'a>,
    /// Optional static compiler check on a complete projected policy before Scope publication.
    pub validate: Option<ValidateDeployment>,
}

/// Read source identities, subject predicates, and action/resource headers once per Policy.
/// # Errors
/// Rejects source that cannot be validated or represented in the Cedar syntax tree.
pub fn statements(source: &CedarPolicySource) -> Result<Vec<StatementTarget>, CedarError> {
    let (policies, _) = crate::validation::parse_and_validate(source)?;
    statements_from_policies(&policies)
}

pub(crate) fn statements_from_policies(
    policies: &cedar_policy::PolicySet,
) -> Result<Vec<StatementTarget>, CedarError> {
    policies
        .policies()
        .map(StatementTarget::from_policy)
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use asc_policy_types::{
        cedar::CedarSchemaReference,
        identifiers::{ResourceId, Revision},
        policy::DeploymentBackend,
    };

    #[test]
    fn embedded_resource_types_and_actions_have_no_cross_type_hierarchy() {
        let schema = crate::schema::load_schema(&crate::schema::embedded_reference()).unwrap();
        assert_eq!(schema.action_groups().count(), 0);
        for ty in schema.entity_types() {
            assert!(schema.ancestors(ty).unwrap().all(|ancestor| ancestor == ty));
        }
    }

    #[test]
    fn selects_only_the_exact_source_rule_and_keeps_its_resource_condition() {
        let source=CedarPolicySource{schema:CedarSchemaReference{schema_id:ResourceId::new(crate::schema::SCHEMA_ID).unwrap(),revision:Revision::new(3).unwrap()},
            text:r#"forbid(principal is SecCore::Subject,action == SecCore::Action::"file.read",resource is SecCore::File)
              when {principal has agentType && principal.agentType == "qoder" && resource.path == "/work/A"};
            forbid(principal is SecCore::Subject,action,resource == SecCore::HttpEndpoint::"remote")
              when {principal has agentType && principal.agentType == "qoder"};
            forbid(principal is SecCore::Subject,action == SecCore::Action::"file.read",resource is SecCore::File)
              when {(principal has agentType && principal.agentType == "qoder") ||
                    (principal has ownerUid && principal.ownerUid == 1000)};"#.into()};
        let rules = statements(&source).unwrap();
        let http = rules.iter().find(|rule| rule.id == "policy1").unwrap();
        assert!(!http.may_match(&["file.read"], "SecCore::File"));
        assert!(http.may_match(&["network.send"], "SecCore::HttpEndpoint"));
        assert!(
            rules
                .iter()
                .find(|r| r.id == "policy2")
                .unwrap()
                .subject
                .is_err()
        );
        let selected = selected_pst(
            &source,
            &DeploymentSelection {
                skipped: Vec::new(),
                backend: DeploymentBackend::ActPlane,
                statement_ids: ["policy0".into()].into(),
                session_ids: BTreeMap::new(),
                fragments: BTreeMap::new(),
            },
        )
        .unwrap();
        let body = selected.policies.values().next().unwrap().body();
        assert_eq!(body.principal, PrincipalConstraint::Any);
        assert_eq!(body.clauses().len(), 1);
        assert!(body.clauses()[0].to_string().contains("/work/A"));
        assert!(!body.clauses()[0].to_string().contains("agentType"));
    }
}
