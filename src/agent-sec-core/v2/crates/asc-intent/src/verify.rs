//! Compare Cedar decisions with reviewed requirements over finite path partitions.
//! Unsupported predicates are never treated as a successful proof.

mod symbolic;
use crate::policy_validation::{absolute_path, pattern_scope};
use crate::requirements::{Action, Effect, Requirements, Rule};
use asc_policy_types::cedar::{AuthorizationPolicy, AuthorizationPolicySet, CedarPolicySource};
use asc_policy_types::identifiers::{ResourceId, Revision};
use cedar_policy::{
    Authorizer, Context, Decision, Entities, EntityId, EntityUid, PolicySet, Request, Schema,
};
use serde::Serialize;
use serde_json::{Value, json};
use std::collections::BTreeSet;
pub use symbolic::check_symbolic;
use thiserror::Error;

/// Limits are applied before evaluating the product of dimensions.
const MAX_CHECKS: usize = 8192;

/// A report covers the named Cedar view only, never kernel enforcement.
#[derive(Debug, Serialize)]
pub struct Report {
    /// Digest of the exact reviewed bytes.
    pub policy_sha256: String,
    /// Hash of the reviewed requirements in canonical struct field order.
    pub requirements_sha256: String,
    /// Digest of the active policies before appending the candidate, if requested.
    pub baseline_version: Option<String>,
    /// Total requests evaluated across the inspected views.
    pub checked: usize,
    /// First witness per view.
    pub violations: Vec<Witness>,
}

/// Reproducible request distinguishing expected from actual access.
#[derive(Debug, Serialize)]
pub struct Witness {
    /// Authored source or composed Sandbox selection.
    pub view: &'static str,
    /// Subject attribute, absent for an untyped agent.
    pub agent_type: Option<String>,
    /// Cedar action.
    pub action: String,
    /// Canonical lexical path or whole-network resource.
    pub target: String,
    /// Write operation if applicable.
    pub operation: Option<String>,
    /// Requirements applying to this request.
    pub requirements: Vec<usize>,
    /// Expected decision.
    pub expected: &'static str,
    /// Observed decision.
    pub actual: &'static str,
    /// Decision on this same request before appending the candidate.
    pub before: Option<&'static str>,
    /// Cedar diagnostic IDs.
    pub matched: Vec<String>,
}

/// Checks fail explicitly on incomplete or incompatible input.
#[derive(Debug, Error)]
pub enum VerificationError {
    /// Invalid reference, schema, source or combined projection.
    #[error("invalid verification input: {0}")]
    Invalid(String),
    /// The checker cannot soundly classify a predicate or invocation.
    #[error("inconclusive: {0}")]
    Unknown(&'static str),
}

fn invalid(e: impl std::fmt::Display) -> VerificationError {
    VerificationError::Invalid(e.to_string())
}
type Result<T> = std::result::Result<T, VerificationError>;
const UNSUPPORTED: VerificationError = VerificationError::Unknown(
    "only file paths, operation, agent type and whole-network predicates are supported",
);
const BUDGET: VerificationError =
    VerificationError::Unknown("verification partition budget exceeded");

#[derive(Default)]
struct Domain {
    paths: BTreeSet<String>,
    agents: BTreeSet<String>,
}

fn root(path: &str) -> (&str, bool) {
    if let Some(prefix) = path.strip_suffix("/**").or_else(|| path.strip_suffix("/*")) {
        (if prefix.is_empty() { "/" } else { prefix }, true)
    } else {
        (path, false)
    }
}

impl Domain {
    // Inspect the parsed EST. Every variable must be consumed by a known atom.
    fn inspect(&mut self, expr: &Value) -> Result<()> {
        for op in ["&&", "||"] {
            if let Some(pair) = expr.get(op) {
                self.inspect(&pair["left"])?;
                return self.inspect(&pair["right"]);
            }
        }
        if let Some(arg) = expr.get("!") {
            return self.inspect(&arg["arg"]);
        }
        if expr["Value"].is_boolean()
            || expr == &json!({"has":{"left":{"Var":"principal"},"attr":"agentType"}})
        {
            return Ok(());
        }
        let path = json!({".":{"left":{"Var":"resource"},"attr":"path"}});
        if let Some(like) = expr.get("like")
            && like["left"] == path
        {
            self.paths
                .insert(pattern_scope(&like["pattern"]).map_err(|_| UNSUPPORTED)?.0);
            return Ok(());
        }
        let eq = expr
            .get("==")
            .or_else(|| expr.get("!="))
            .ok_or(UNSUPPORTED)?;
        for (field, literal) in [(&eq["left"], &eq["right"]), (&eq["right"], &eq["left"])] {
            if field == &path
                && let Some(s) = literal["Value"].as_str().filter(|p| absolute_path(p))
            {
                self.paths.insert(s.to_owned());
                return Ok(());
            }
            if field == &json!({".":{"left":{"Var":"principal"},"attr":"agentType"}})
                && let Some(s) = literal["Value"].as_str()
            {
                self.agents.insert(s.to_owned());
                return Ok(());
            }
            if field
                == &json!({".":{"left":{".":{"left":{"Var":"context"},"attr":"input"}},"attr":"operation"}})
                && literal["Value"]["__entity"]["type"] == "SecCore::WriteOperation"
            {
                return Ok(());
            }
        }
        Err(UNSUPPORTED)
    }

    fn collect(&mut self, policies: &PolicySet, active: bool) -> Result<()> {
        for p in policies.policies() {
            let est = p.to_json().map_err(invalid)?;
            let action = est["action"]["entity"]["id"].as_str().ok_or(UNSUPPORTED)?;
            if active && action == "process.spawn" {
                continue;
            }
            // Cedar represents "is T in E" as an "is" header with an extra
            // membership operand. A fixed probe identity cannot stand for E.
            if !est["principal"]["in"].is_null()
                || !est["resource"]["in"].is_null()
                || est["action"]["op"] != "=="
                || !matches!(
                    action,
                    "file.read" | "file.write" | "file.exec" | "network.use"
                )
                || !matches!(est["principal"]["op"].as_str(), Some("All" | "is"))
                || !(matches!(est["resource"]["op"].as_str(), Some("All" | "is"))
                    || action == "network.use"
                        && est["resource"]["op"] == "=="
                        && est["resource"]["entity"]["id"] == "all")
            {
                return Err(UNSUPPORTED);
            }
            if let Some(value) = p.annotation("advice") {
                crate::policy_validation::escalation_message(value).map_err(|_| UNSUPPORTED)?;
            }
            for condition in est["conditions"].as_array().ok_or(UNSUPPORTED)? {
                self.inspect(&condition["body"])?;
            }
        }
        Ok(())
    }

    fn representatives(&self) -> Result<BTreeSet<String>> {
        let mut paths = self.paths.clone();
        for parent in &self.paths {
            // Include a fresh child outside every named subregion. Exact predicates
            // distinguish a directory itself from this residual subtree.
            let prefix = parent.trim_end_matches('/');
            let child = (0..=self.paths.len())
                .map(|n| format!("{prefix}/__probe{n}"))
                .find(|p| {
                    !self
                        .paths
                        .iter()
                        .any(|x| x == p || x.strip_prefix(p).is_some_and(|s| s.starts_with('/')))
                })
                .filter(|p| absolute_path(p))
                .ok_or(BUDGET)?;
            paths.insert(child);
        }
        Ok(paths)
    }
}

#[derive(Clone, Copy)]
struct Probe<'a> {
    agent: Option<&'a str>,
    action: &'a str,
    path: &'a str,
    operation: Option<&'a str>,
}

impl Probe<'_> {
    fn matches(self, r: &Rule) -> bool {
        if r.action.name() != self.action
            || r.action == Action::Modify && self.operation != Some("write")
            || r.action == Action::Delete && self.operation != Some("delete")
        {
            return false;
        }
        r.path.as_deref().is_none_or(|path| {
            let (base, tree) = root(path);
            self.path == base
                || tree
                    && (base == "/"
                        || self
                            .path
                            .strip_prefix(base)
                            .is_some_and(|s| s.starts_with('/')))
        })
    }

    fn expected(self, spec: &Requirements) -> (&'static str, Vec<usize>) {
        let mut expected = "ungranted";
        let mut ids = vec![];
        if spec.agent_type.is_none() || spec.agent_type.as_deref() == self.agent {
            for (i, r) in spec
                .rules
                .iter()
                .enumerate()
                .filter(|(_, r)| self.matches(r))
            {
                ids.push(i + 1);
                expected = match (expected, r.effect) {
                    ("forbid", _) | (_, Effect::Deny) => "forbid",
                    ("confirm", _) | (_, Effect::Confirm) => "confirm",
                    _ => "allow",
                };
            }
        }
        (expected, ids)
    }

    fn request(self, schema: &Schema) -> Result<(Request, Entities)> {
        let uid = |kind: &str, id: &str| -> Result<EntityUid> {
            Ok(EntityUid::from_type_name_and_id(
                format!("SecCore::{kind}").parse().map_err(invalid)?,
                EntityId::new(id),
            ))
        };
        let network = self.action == "network.use";
        let principal = uid("Subject", "request")?;
        let action = uid("Action", self.action)?;
        let resource = uid(if network { "Network" } else { "File" }, self.path)?;
        let attrs = self
            .agent
            .map_or_else(|| json!({}), |agent| json!({"agentType":agent}));
        let entities = Entities::from_json_value(
            json!([
                {"uid":{"type":"SecCore::Subject","id":"request"},"attrs":attrs,"parents":[]},
                {"uid":{"type":if network{"SecCore::Network"}else{"SecCore::File"},"id":self.path},
                 "attrs":if network{json!({})}else{json!({"path":self.path})},"parents":[]}
            ]),
            Some(schema),
        )
        .map_err(invalid)?;
        let context = match self.action {
            "file.read" => json!({"input":{"program":"/probe"}}),
            "file.write" => {
                json!({"input":{"program":"/probe","operation":{"__entity":{"type":"SecCore::WriteOperation","id":self.operation}}}})
            }
            "file.exec" => json!({"input":{"cwd":"/","arg_count":0,"args":[]}}),
            _ => json!({}),
        };
        let context =
            Context::from_json_value(context, Some((schema, &action))).map_err(invalid)?;
        Ok((
            Request::new(principal, action, resource, context, Some(schema)).map_err(invalid)?,
            entities,
        ))
    }

    fn evaluate(
        self,
        spec: &Requirements,
        schema: &Schema,
        set: &PolicySet,
        baseline: Option<&PolicySet>,
    ) -> Result<Option<Witness>> {
        let (expected, requirements) = self.expected(spec);
        let (request, entities) = self.request(schema)?;
        let decide = |set: &PolicySet| -> Result<(&'static str, Vec<String>)> {
            let response = Authorizer::new().is_authorized(&request, set, &entities);
            if response.diagnostics().errors().next().is_some() {
                return Err(VerificationError::Unknown("Cedar evaluation error"));
            }
            let mut matched = Vec::new();
            let mut approval = false;
            let mut ordinary = false;
            for id in response.diagnostics().reason() {
                let p = set.policy(id).ok_or(UNSUPPORTED)?;
                approval |= p.annotation("advice").is_some();
                ordinary |= p.annotation("advice").is_none();
                matched.push(id.to_string());
            }
            matched.sort();
            let actual = match response.decision() {
                Decision::Allow
                    if approval
                        && !ordinary
                        && matches!(self.action, "file.read" | "file.write") =>
                {
                    "confirmation_without_grant"
                }
                Decision::Allow if approval => "confirm",
                Decision::Allow => "allow",
                Decision::Deny if !matched.is_empty() => "forbid",
                Decision::Deny => "ungranted",
            };
            Ok((actual, matched))
        };
        let (actual, matched) = decide(set)?;
        let active = baseline.is_some();
        if expected == actual || active && expected == "ungranted" && actual == "forbid" {
            return Ok(None);
        }
        Ok(Some(Witness {
            view: if active {
                "active_sandbox"
            } else {
                "candidate"
            },
            agent_type: self.agent.map(str::to_owned),
            action: self.action.to_owned(),
            target: self.path.to_owned(),
            operation: self.operation.map(str::to_owned),
            requirements,
            expected,
            actual,
            before: baseline.map(|set| decide(set).map(|d| d.0)).transpose()?,
            matched,
        }))
    }
}

fn compare(
    spec: &Requirements,
    schema: &Schema,
    set: &PolicySet,
    baseline: Option<&PolicySet>,
    report: &mut Report,
) -> Result<()> {
    let active = baseline.is_some();
    let mut domain = Domain::default();
    domain.paths.insert("/".into());
    domain.agents.extend(spec.agent_type.iter().cloned());
    for path in spec.rules.iter().filter_map(|r| r.path.as_deref()) {
        domain.paths.insert(root(path).0.to_owned());
    }
    domain.collect(set, active)?;
    let agents = if active && spec.agent_type.is_some() {
        vec![spec.agent_type.as_deref()]
    } else {
        let other = (0..=domain.agents.len())
            .map(|n| format!("other{n}"))
            .find(|x| !domain.agents.contains(x))
            .ok_or(BUDGET)?;
        domain.agents.insert(other);
        domain
            .agents
            .iter()
            .map(|s| Some(s.as_str()))
            .chain([None])
            .collect()
    };
    if domain.paths.len().saturating_mul(agents.len()) > MAX_CHECKS / 8 {
        return Err(BUDGET);
    }
    let paths = domain.representatives()?;
    let mut check = |probe: Probe<'_>| -> Result<bool> {
        if report.checked >= MAX_CHECKS {
            return Err(BUDGET);
        }
        report.checked += 1;
        if let Some(w) = probe.evaluate(spec, schema, set, baseline)? {
            report.violations.push(w);
            return Ok(false);
        }
        Ok(true)
    };
    for agent in agents {
        if !check(Probe {
            agent,
            action: "network.use",
            path: "all",
            operation: None,
        })? {
            return Ok(());
        }
        for path in &paths {
            for (action, operation) in [
                ("file.read", None),
                ("file.exec", None),
                ("file.write", Some("write")),
                ("file.write", Some("create")),
                ("file.write", Some("delete")),
                ("file.write", Some("rename")),
                ("file.write", Some("setattr")),
            ] {
                if active && operation.is_some_and(|op| op != "write") {
                    continue;
                }
                if !check(Probe {
                    agent,
                    action,
                    path,
                    operation,
                })? {
                    return Ok(());
                }
            }
        }
    }
    Ok(())
}

/// Check candidate bytes and optionally an additive Sandbox preview using production selectors.
/// The reference interpreter reads requirements directly, independently of the compiler.
///
/// # Errors
/// Rejects malformed inputs, unsupported expressions and oversized partitions.
pub fn verify(
    spec: &Requirements,
    text: &str,
    active: Option<AuthorizationPolicySet>,
) -> Result<Report> {
    use sha2::{Digest as _, Sha256};
    spec.validate().map_err(invalid)?;
    if text.len() > crate::MAX_POLICY_BYTES {
        return Err(BUDGET);
    }
    let source = CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text: text.to_owned(),
    };
    asc_policy_cedar::selection::ValidatedPolicy::parse(&source).map_err(invalid)?;
    let schema = asc_policy_cedar::schema::load_schema(&source.schema).map_err(invalid)?;
    let policies: PolicySet = text.parse().map_err(invalid)?;
    let mut report = Report {
        requirements_sha256: format!(
            "{:x}",
            Sha256::digest(serde_json::to_vec(spec).map_err(invalid)?)
        ),
        policy_sha256: format!("{:x}", Sha256::digest(text)),
        baseline_version: active.as_ref().map(|a| a.version.clone()),
        checked: 0,
        violations: vec![],
    };
    compare(spec, &schema, &policies, None, &mut report)?;
    if let Some(mut snapshot) = active {
        let baseline =
            asc_pdp_runtime::PdpRuntime::from_policy_set(snapshot.clone()).map_err(invalid)?;
        snapshot.policies.push(AuthorizationPolicy {
            policy_id: ResourceId::new("intent-preview").map_err(invalid)?,
            revision: Revision::new(1).map_err(invalid)?,
            source,
        });
        let runtime = asc_pdp_runtime::PdpRuntime::from_policy_set(snapshot).map_err(invalid)?;
        compare(
            spec,
            &schema,
            runtime.selected_policies(),
            Some(baseline.selected_policies()),
            &mut report,
        )?;
    }
    Ok(report)
}
