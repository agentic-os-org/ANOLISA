//! Explicit authoring choices. Incomplete suggestions never reach the compiler.

use crate::spec::{PathPattern, cedar_string, parse_path};
use crate::{
    Artifact, PolicyError, SpecError, confirmation_gaps, prepare_task_policy, render_task_policy,
    validate_task_agent_type,
};
use serde::{Deserialize, Serialize};
use std::fmt::Write as _;
use thiserror::Error;

/// Separate from the original flat init schema and the daemon's candidate format.
pub const VERSION: &str = "asc.intent.requirements.v1";
/// Keeps the quadratic conflict check and review output bounded.
pub const MAX_RULES: usize = 64;

/// How a request participates in the authorization decision.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Effect {
    /// Explicit grant.
    Allow,
    /// Prohibition, including under another grant.
    Deny,
    /// Grant requiring command-level confirmation.
    Confirm,
}

/// Operations available in the guided authoring surface.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Action {
    /// Content read.
    Read,
    /// File write family, including deletion.
    Write,
    /// Ordinary file content changes only.
    Modify,
    /// Deletion only.
    Delete,
    /// Execution of an executable path.
    Exec,
    /// Whole-network use.
    Network,
}

impl Action {
    /// Cedar action name.
    pub fn name(self) -> &'static str {
        match self {
            Self::Read => "file.read",
            Self::Write | Self::Modify | Self::Delete => "file.write",
            Self::Exec => "file.exec",
            Self::Network => "network.use",
        }
    }
}

/// One proposed or confirmed choice. A missing file target needs a question.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Rule {
    /// Requested action.
    pub action: Action,
    /// Decision or approval requirement.
    pub effect: Effect,
    /// Exact path, or a directory with a trailing /**.
    pub path: Option<String>,
    /// One-based task line when extracted from text.
    pub line: Option<usize>,
}

/// Untrusted extraction response with outstanding, unrepresentable requirements.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Suggestions {
    /// Proposed choices only.
    pub rules: Vec<Rule>,
    /// Each gap blocks export until explicitly resolved by a supported local choice.
    pub unresolved: Vec<String>,
}

/// Perform a single extraction. Interactive answers remain in the calling process.
///
/// # Errors
/// Rejects malformed or unsupported provider output without echoing it.
pub fn extract(
    provider: &dyn asc_model_client::provider::ModelProvider,
    model: &str,
    task: &str,
    deadline: std::time::Instant,
) -> Result<Suggestions, crate::IntentError> {
    use crate::IntentError;
    crate::intent_extraction::validate_model(model)?;
    let lines: Vec<_> = task
        .lines()
        .enumerate()
        .map(|(i, l)| format!("[{}] {l}", i + 1))
        .collect();
    let response = provider.complete(
        model,
        include_str!("../prompts/requirements.md"),
        &lines.join("\n"),
        deadline,
    )?;
    if response.len() > asc_model_client::provider::MAX_CONTENT_BYTES {
        return Err(IntentError::InvalidResponse);
    }
    let result: Suggestions =
        serde_json::from_str(&response).map_err(|_| IntentError::InvalidDraft)?;
    result.check(task).map_err(|_| IntentError::InvalidDraft)?;
    Ok(result)
}

impl Suggestions {
    /// Validate citations against the original task before showing model suggestions.
    ///
    /// # Errors
    /// Rejects missing citations, invented paths, oversized output and empty suggestions.
    pub fn check(&self, task: &str) -> Result<(), RequirementError> {
        if self.rules.len() > MAX_RULES
            || !crate::reasons_valid(&self.unresolved)
            || (self.rules.is_empty() && self.unresolved.is_empty())
        {
            return Err(RequirementError::InvalidDraft);
        }
        for rule in &self.rules {
            let line = rule
                .line
                .and_then(|n| n.checked_sub(1))
                .and_then(|i| task.lines().nth(i))
                .filter(|l| !l.trim().is_empty())
                .ok_or(RequirementError::InvalidDraft)?;
            if let Some(path) = &rule.path {
                let literal = path
                    .strip_suffix("/**")
                    .or_else(|| path.strip_suffix("/*"))
                    .unwrap_or(path);
                // A prefix of a filename or suffix of another absolute path is not evidence.
                let continues = |c: char| c.is_ascii_alphanumeric() || "/._-+~*".contains(c);
                let cited = !literal.is_empty()
                    && line.match_indices(literal).any(|(start, _)| {
                        let rest = &line[start + literal.len()..];
                        !line[..start].ends_with(continues)
                            && (!rest.starts_with(continues)
                                || line[start..].starts_with(path)
                                    && !line[start + path.len()..].starts_with(continues))
                    });
                if rule.action == Action::Network || !cited || parse_path(path).is_err() {
                    return Err(RequirementError::InvalidDraft);
                }
            }
        }
        Ok(())
    }
}

/// Explicit inputs to the compiler and to independent verification.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Requirements {
    /// Must be `VERSION`.
    pub format_version: String,
    /// Optional task subject guard.
    pub agent_type: Option<String>,
    /// Requirements are identified by position, starting at one.
    pub rules: Vec<Rule>,
}

/// Local diagnostics. No inferred paths or identity are substituted on failure.
#[derive(Debug, Error)]
pub enum RequirementError {
    /// A response has no verifiable source or violates the extraction budget.
    #[error("invalid or unsupported requirement suggestions")]
    InvalidDraft,
    /// An input is outside this schema's budget.
    #[error("expected asc.intent.requirements.v1 with 1..=64 rules")]
    Format,
    /// A target is missing or not applicable.
    #[error("R{0} needs one absolute file target or directory tree (network has no path)")]
    Target(usize),
    /// Approval is a launch-time concept.
    #[error("R{0} cannot request per-operation approval for delete or modify")]
    Approval(usize),
    /// Contradictory requirements must be resolved by the author.
    #[error("R{0} conflicts with R{1}: review the denied range or approval requirement")]
    Conflict(usize, usize),
    /// Invalid literal.
    #[error(transparent)]
    Path(#[from] SpecError),
    /// Rejected by the same frontend as task proposals.
    #[error(transparent)]
    Policy(#[from] PolicyError),
}

/// One requirement may expand into a permission and an approval statement.
#[derive(Debug, Serialize)]
pub struct Preview {
    /// Strict-checked, unapproved artifact.
    pub artifact: Artifact,
    /// One-based final statement positions for each requirement in input order.
    pub statements: Vec<Vec<usize>>,
}

fn covers(outer: &Rule, inner: &Rule) -> bool {
    if outer.action != inner.action
        && !(outer.action == Action::Write
            && matches!(inner.action, Action::Modify | Action::Delete))
    {
        return false;
    }
    covers_target(outer, inner)
}

fn covers_target(outer: &Rule, inner: &Rule) -> bool {
    match (&outer.path, &inner.path) {
        (Some(a), Some(b)) => match (parse_path(a), parse_path(b)) {
            (Ok(PathPattern::Exact(p)), Ok(PathPattern::Exact(q))) => p == q,
            (Ok(PathPattern::Subtree(p)), Ok(PathPattern::Subtree(q) | PathPattern::Exact(q))) => {
                p == "/" || q == p || q.strip_prefix(&p).is_some_and(|rest| rest.starts_with('/'))
            }
            _ => false,
        },
        (None, None) => true,
        _ => false,
    }
}

fn is_output(rule: &Rule) -> bool {
    rule.effect != Effect::Deny && matches!(rule.action, Action::Write | Action::Modify)
}

impl Requirements {
    /// Ask once when a task combines input and output and leaves networking open.
    pub fn needs_network_choice(&self) -> bool {
        !self.rules.iter().any(|r| r.action == Action::Network)
            && self.rules.iter().any(is_output)
            && self
                .rules
                .iter()
                .any(|r| r.action == Action::Read && r.effect != Effect::Deny)
    }

    /// Identify data inputs that still need a decision about preserving originals.
    /// Content-only protection leaves deletion undecided. An explicit deletion
    /// restriction or a ban on all writes already answers that question.
    pub fn unprotected_inputs(&self) -> Vec<usize> {
        if !self.rules.iter().any(is_output) {
            return Vec::new();
        }
        let mut inputs = Vec::new();
        for (index, input) in self.rules.iter().enumerate() {
            if input.action != Action::Read || input.effect == Effect::Deny || input.path.is_none()
            {
                continue;
            }
            // A narrow exception does not answer the question for a broader tree.
            let decided = self.rules.iter().any(|r| {
                r.effect == Effect::Deny
                    && matches!(r.action, Action::Write | Action::Delete)
                    && covers_target(r, input)
            });
            if !decided && !inputs.iter().any(|&i| covers_target(&self.rules[i], input)) {
                inputs.retain(|&i| !covers_target(input, &self.rules[i]));
                inputs.push(index);
            }
        }
        inputs
    }

    /// Whether the entire input already has an explicit ban on content changes.
    pub fn protects_content(&self, input: &Rule) -> bool {
        self.rules.iter().any(|r| {
            r.effect == Effect::Deny
                && matches!(r.action, Action::Write | Action::Modify)
                && covers_target(r, input)
        })
    }

    /// Find output grants that would be blocked in whole or part by protecting this input.
    pub fn overlapping_outputs(&self, input: &Rule) -> Vec<usize> {
        self.rules
            .iter()
            .enumerate()
            .filter_map(|(i, r)| {
                (is_output(r) && (covers_target(r, input) || covers_target(input, r))).then_some(i)
            })
            .collect()
    }

    /// Check scope, approval expressiveness, missing input and contradictory rules.
    ///
    /// # Errors
    /// Rejects a grant fully covered by a prohibition. Narrow exceptions are intentional.
    pub fn validate(&self) -> Result<(), RequirementError> {
        if self.format_version != VERSION || !(1..=MAX_RULES).contains(&self.rules.len()) {
            return Err(RequirementError::Format);
        }
        if let Some(agent) = &self.agent_type {
            validate_task_agent_type(agent)?;
            if agent.chars().any(|ch| {
                matches!(ch, '\u{061c}' | '\u{200e}'..='\u{200f}' | '\u{2028}'..='\u{202e}' | '\u{2066}'..='\u{2069}')
            }) {
                return Err(PolicyError::AgentType.into());
            }
        }
        for (i, r) in self.rules.iter().enumerate() {
            match (r.action, &r.path) {
                (Action::Network, None) => {}
                (Action::Network, _) | (_, None) => return Err(RequirementError::Target(i + 1)),
                (_, Some(path)) => {
                    parse_path(path)?;
                }
            }
            if r.effect == Effect::Confirm && matches!(r.action, Action::Delete | Action::Modify) {
                return Err(RequirementError::Approval(i + 1));
            }
            for (j, other) in self.rules[..i].iter().enumerate() {
                if r.effect != other.effect
                    && ((r.effect == Effect::Deny && covers(r, other))
                        || (other.effect == Effect::Deny && covers(other, r))
                        || (r.effect == Effect::Confirm
                            && covers(r, other)
                            && other.effect == Effect::Allow)
                        || (other.effect == Effect::Confirm
                            && covers(other, r)
                            && r.effect == Effect::Allow))
                {
                    return Err(RequirementError::Conflict(j + 1, i + 1));
                }
            }
        }
        Ok(())
    }

    /// Compile the reviewable policy, keeping statement provenance across guard insertion.
    ///
    /// # Errors
    /// Propagates validation, rendering and confirmation-scope failures.
    pub fn compile(&self) -> Result<Preview, RequirementError> {
        self.validate()?;
        let mut text = String::new();
        let mut statements = Vec::new();
        let mut id = 0;
        for r in &self.rules {
            let first = id + 1;
            if r.effect == Effect::Confirm && r.action != Action::Network {
                id += 1;
                r.emit(&mut text, id, Effect::Allow)?;
            }
            id += 1;
            r.emit(&mut text, id, r.effect)?;
            statements.push((first..=id).collect());
        }
        let draft = prepare_task_policy(&text)?;
        if !confirmation_gaps(&draft.text)?.is_empty() {
            return Err(PolicyError::Advice.into());
        }
        let text = render_task_policy(&draft.text, self.agent_type.as_deref(), None)
            .map_err(|_| PolicyError::Validation)?;
        Ok(Preview {
            artifact: Artifact { text, ..draft },
            statements,
        })
    }
}

impl Rule {
    fn emit(&self, out: &mut String, id: usize, effect: Effect) -> Result<(), RequirementError> {
        let _ = writeln!(out, "@id(\"{id}\")");
        if effect == Effect::Confirm {
            out.push_str(r#"@advice("{\"verdict\":\"escalate\",\"message\":\"Confirm this command before launch\"}")"#);
            out.push('\n');
        }
        let verb = if effect == Effect::Deny {
            "forbid"
        } else {
            "permit"
        };
        let _ = write!(
            out,
            "{verb}(principal is SecCore::Subject, action == SecCore::Action::\"{}\", ",
            self.action.name()
        );
        if let Some(path) = &self.path {
            out.push_str("resource is SecCore::File) when { ");
            match parse_path(path)? {
                PathPattern::Exact(p) => {
                    let _ = write!(out, "resource.path == {}", cedar_string(&p));
                }
                PathPattern::Subtree(p) => {
                    let glob = format!("{}/*", p.trim_end_matches('/'));
                    let _ = write!(
                        out,
                        "(resource.path == {} || resource.path like {})",
                        cedar_string(&p),
                        cedar_string(&glob)
                    );
                }
            }
            match self.action {
                Action::Delete => out
                    .push_str(" && context.input.operation == SecCore::WriteOperation::\"delete\""),
                Action::Modify => out
                    .push_str(" && context.input.operation == SecCore::WriteOperation::\"write\""),
                _ => {}
            }
            out.push_str(" };\n");
        } else {
            out.push_str("resource == SecCore::Network::\"all\");\n");
        }
        Ok(())
    }
}
