//! Uses the shared frontend and Cedar evaluator without replacing their semantics.

use std::collections::{BTreeSet, HashMap};

use asc_policy_cedar::advice::Advice;
use asc_policy_cedar::is_displayable_annotation;
use asc_policy_cedar::selection::{SelectedStatement, Selection, StatementRef, ValidatedStatement};
use asc_policy_types::cedar::AuthorizationPolicy;
use asc_policy_types::denial::{Denial, DenialRule};
use cedar_policy::{AuthorizationError, Authorizer, Effect, Policy, PolicyId, PolicySet};

use crate::{PdpError, path_conditions, request::Query};

#[derive(Default)]
pub(crate) struct CompiledPolicySet {
    policies: PolicySet,
    sources: HashMap<PolicyId, StatementRef>,
    pub boundaries: BTreeSet<String>,
}

pub(crate) struct Outcome<'a> {
    pub allowed: bool,
    pub forbids: Vec<Rule<'a>>,
    pub advice: Vec<Advice>,
}

pub(crate) struct Rule<'a> {
    action: &'static str,
    source: &'a StatementRef,
    policy: &'a Policy,
}

// Bound pending decisions independently of the number and size of PAP policies.
fn evidence(mut rules: Vec<Rule<'_>>) -> (Vec<DenialRule>, usize) {
    const MAX_RULES: usize = 16;
    rules.sort_unstable_by_key(|rule| (rule.action, rule.policy.id()));
    let omitted = rules.len().saturating_sub(MAX_RULES);
    let references = rules
        .into_iter()
        .take(MAX_RULES)
        .map(|rule| DenialRule {
            action: rule.action,
            policy_id: rule.source.policy_id.clone(),
            revision: rule.source.revision,
            statement_id: rule.source.statement_id.clone(),
            rule_id: rule
                .policy
                .annotation("id")
                .filter(|id| id.len() <= 128 && is_displayable_annotation(id))
                .map(str::to_owned),
        })
        .collect();
    (references, omitted)
}

pub(crate) fn forbidden(rules: Vec<Rule<'_>>, target: Option<&'static str>) -> PdpError {
    let messages: BTreeSet<_> = rules
        .iter()
        .filter_map(|rule| rule.policy.annotation("message"))
        .map(str::trim)
        .collect();
    let message = if messages.is_empty() {
        let actions: BTreeSet<_> = rules.iter().map(|rule| rule.action).collect();
        let actions = actions.into_iter().collect::<Vec<_>>().join(" and ");
        match target {
            Some(target) => format!("Policy explicitly forbids {actions} for {target}."),
            None => format!("Policy explicitly forbids {actions}."),
        }
    } else {
        let mut text = messages
            .iter()
            .take(3)
            .copied()
            .collect::<Vec<_>>()
            .join(" ");
        if messages.len() > 3 {
            text.push_str(" …");
        }
        text
    };
    let (matched_rules, omitted_rules) = evidence(rules);
    PdpError::Denied(
        Denial::ExplicitForbid {
            matched_rules,
            omitted_rules,
        },
        message,
    )
}

impl CompiledPolicySet {
    pub(super) fn selected_policies(&self) -> &PolicySet {
        &self.policies
    }

    pub fn from_members(members: &[AuthorizationPolicy]) -> Result<Self, PdpError> {
        let mut compiled = Self::default();
        for member in members {
            let parsed = asc_policy_cedar::selection::ValidatedPolicy::parse(&member.source)?;
            if !parsed.request_eligible.map_err(PdpError::Configuration)? {
                return Err(PdpError::Configuration(format!(
                    "{} has no Sandbox request statements",
                    member.policy_id
                )));
            }
            for rule in &parsed.statements {
                let statement = ValidatedStatement {
                    policy_id: &member.policy_id,
                    revision: member.revision,
                    schema: &member.source.schema,
                    rule,
                };
                let choice = crate::selection::select(&statement);
                compiled.add_selected(&statement, &choice)?;
            }
        }
        Ok(compiled)
    }

    pub fn from_selected<'a>(
        statements: impl IntoIterator<Item = (ValidatedStatement<'a>, &'a Selection)>,
    ) -> Result<Self, PdpError> {
        let mut compiled = Self::default();
        for (statement, choice) in statements {
            compiled.add_selected(&statement, choice)?;
        }
        Ok(compiled)
    }

    fn add_selected(
        &mut self,
        statement: &ValidatedStatement<'_>,
        choice: &Selection,
    ) -> Result<(), PdpError> {
        if &choice.source.policy_id != statement.policy_id
            || choice.source.revision != statement.revision
            || choice.source.statement_id != statement.rule.id
        {
            return Err(PdpError::Configuration(format!(
                "selection does not belong to {} revision {} statement {}",
                statement.policy_id,
                statement.revision.get(),
                statement.rule.id
            )));
        }
        let fragment;
        let policy = match &choice.selected {
            SelectedStatement::Whole | SelectedStatement::Undetermined => statement.rule.policy(),
            SelectedStatement::Fragment { cedar, .. } => {
                fragment = Policy::parse(Some(PolicyId::new(&statement.rule.id)), cedar)
                    .map_err(|error| PdpError::Evaluation(error.to_string()))?;
                &fragment
            }
            SelectedStatement::Unrelated
            | SelectedStatement::Skipped(_)
            | SelectedStatement::Unsupported(_) => return Ok(()),
        };
        // Preserve the original statement ID even when sibling branches or statements were omitted.
        let policy_id = statement.policy_id;
        let id = format!(
            "{}:{}:{}:{}",
            policy_id.as_str().len(),
            policy_id,
            statement.revision.get(),
            policy.id()
        );
        let policy = policy.new_id(PolicyId::new(id));
        path_conditions::collect_boundaries(&policy, true, &mut self.boundaries)?;
        self.sources
            .insert(policy.id().clone(), choice.source.clone());
        self.policies
            .add(policy)
            .map_err(|error| PdpError::Evaluation(error.to_string()))
    }

    fn rule(&self, action: &'static str, id: &PolicyId) -> Result<Rule<'_>, PdpError> {
        let (Some(source), Some(policy)) = (self.sources.get(id), self.policies.policy(id)) else {
            return Err(PdpError::Evaluation(format!(
                "missing diagnostic policy {id}"
            )));
        };
        Ok(Rule {
            action,
            source,
            policy,
        })
    }

    pub fn evaluate(&self, query: &Query) -> Result<Outcome<'_>, PdpError> {
        let response =
            Authorizer::new().is_authorized(&query.request, &self.policies, &query.entities);
        let errors: Vec<_> = response
            .diagnostics()
            .errors()
            .map(|AuthorizationError::PolicyEvaluationError(error)| {
                self.rule(query.action, error.policy_id())
            })
            .collect::<Result<_, _>>()?;
        if !errors.is_empty() {
            let (failed_rules, omitted_rules) = evidence(errors);
            return Err(PdpError::Denied(
                Denial::EvaluationError {
                    failed_rules,
                    omitted_rules,
                },
                format!("Policy evaluation failed for {}.", query.action),
            ));
        }
        let mut outcome = Outcome {
            allowed: response.decision() == cedar_policy::Decision::Allow,
            forbids: Vec::new(),
            advice: Vec::new(),
        };
        for id in response.diagnostics().reason() {
            let rule = self.rule(query.action, id)?;
            if rule.policy.effect() == Effect::Forbid {
                outcome.forbids.push(rule);
            } else if let Some(value) = rule.policy.annotation("advice") {
                outcome.advice.push(
                    Advice::parse(value)
                        .map_err(|error| PdpError::Evaluation(error.to_string()))?,
                );
            }
        }
        Ok(outcome)
    }
}
