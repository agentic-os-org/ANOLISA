//! Build a conservative file ruleset from a mixed, launch-qualified Cedar policy.

#[cfg(test)]
mod tests;

use std::collections::BTreeMap;
use std::fs;
use std::path::Path;

use asc_policy_cedar::deployment::split_subject;
use asc_policy_types::cedar::CedarPolicySource;
use cedar_policy::pst::{BinaryOp, Clause, Effect, Expr, ResourceConstraint, Template};
use landlock::{ABI, AccessFs, BitFlags};

use crate::policy::{
    Constraints, Scope, actions, only_non_file_actions, paths, write_operation_equality,
};
use crate::{LandlockError, MAX_PATHS, invalid};

fn content_access() -> BitFlags<AccessFs> {
    AccessFs::WriteFile | AccessFs::Truncate
}

fn read_access() -> BitFlags<AccessFs> {
    AccessFs::ReadFile | AccessFs::ReadDir
}

fn entry_access() -> BitFlags<AccessFs> {
    AccessFs::from_write(ABI::V3) & !content_access()
}

pub(super) struct Plan {
    pub access: BTreeMap<Scope, BitFlags<AccessFs>>,
    pub diagnostics: Vec<String>,
}

pub(super) fn compile(
    source: &CedarPolicySource,
    executable: &Path,
    uid: u32,
) -> Result<Plan, LandlockError> {
    let syntax = asc_policy_cedar::pst(source)?;
    let is_cosh = ["/usr/bin/cosh", "/usr/local/bin/cosh"]
        .iter()
        .filter_map(|path| fs::canonicalize(path).ok())
        .any(|path| path == executable);
    let mut diagnostics = Vec::new();
    let mut read = Constraints::default();
    let mut content = Constraints::default();
    let mut entries = Constraints::default();
    let mut total_paths = 0;
    for (id, statement) in &syntax.policies {
        let body = statement.body();
        let label = body
            .annotations
            .iter()
            .find(|(name, _)| name.as_str() == "id")
            .map_or_else(|| id.0.as_str(), |(_, value)| value.as_str());
        if only_non_file_actions(&body.action) {
            diagnostics.push(format!("Cedar statement {label}: skipped non-file action"));
            continue;
        }
        let (subject, residual) = split_subject(statement)?;
        if let Some(subject) = subject {
            if !is_cosh {
                return Err(invalid(format!(
                    "Cedar statement {label}: cannot verify agentType for {}",
                    executable.display()
                )));
            }
            if subject.agent_type != "cosh" || subject.owner_uid.is_some_and(|owner| owner != uid) {
                continue;
            }
        }
        let guarded = body.annotations.keys().any(|name| name.as_str() != "id");
        let restrict = body.effect == Effect::Forbid || guarded;
        let rule = match lower(residual.body(), restrict) {
            Ok(rule) => rule,
            Err(error) if !restrict => {
                diagnostics.push(format!("Cedar statement {label}: skipped grant: {error}"));
                continue;
            }
            Err(error) => {
                return Err(invalid(format!("Cedar statement {label}: {error}")));
            }
        };
        total_paths += rule.scopes.len();
        if total_paths > MAX_PATHS {
            return Err(invalid("too many Landlock projection paths"));
        }
        let effect = if restrict {
            Effect::Forbid
        } else {
            Effect::Permit
        };
        if guarded {
            diagnostics.push(format!(
                "Cedar statement {label}: file access denied because runtime advice is unavailable"
            ));
        }
        for (constraints, access) in [
            (&mut read, read_access()),
            (&mut content, content_access()),
            (&mut entries, entry_access()),
        ] {
            if rule.access.intersects(access) {
                constraints.apply(effect, rule.positive, &rule.scopes);
            }
        }
    }
    if total_paths == 0 {
        return Err(invalid("the policy has no applicable Landlock file rules"));
    }

    let mut plan = Plan {
        access: BTreeMap::new(),
        diagnostics,
    };
    for (constraints, access, directories_only) in [
        (read, read_access(), false),
        (content, content_access(), false),
        (entries, entry_access(), true),
    ] {
        for grant in constraints.grants(directories_only)? {
            let access = if grant.tree {
                access
            } else {
                access & (content_access() | AccessFs::ReadFile)
            };
            *plan.access.entry(grant).or_default() |= access;
        }
    }
    Ok(plan)
}

struct Rule {
    access: BitFlags<AccessFs>,
    positive: bool,
    scopes: Vec<Scope>,
}

fn lower(body: &Template, restrict: bool) -> Result<Rule, LandlockError> {
    if !matches!(body.resource, ResourceConstraint::Any)
        && !matches!(&body.resource, ResourceConstraint::Is(name) if name.to_string() == "SecCore::File")
    {
        return Err(invalid("expected a file resource"));
    }
    let rights = actions(&body.action)?;
    let clauses = body.clauses();
    let operation = match clauses.as_slice() {
        [Clause::When(expr)] => operation_condition(expr),
        _ => None,
    };
    if restrict && rights.write && operation.is_none() {
        return Err(invalid(
            "file.write restriction includes setattr, which Landlock cannot enforce",
        ));
    }

    let mut access = BitFlags::empty();
    if rights.read {
        access |= read_access();
    }
    if rights.write {
        access |= AccessFs::from_write(ABI::V3);
    }
    let mut rule = Rule {
        access,
        positive: true,
        scopes: Vec::new(),
    };
    rule.scopes = match clauses.as_slice() {
        [] => vec![Scope::new("/", true)?],
        [Clause::When(expr)] => {
            if let Some((condition, operation)) = operation {
                if rights.read || !rights.write {
                    return Err(invalid("operation predicates require file.write"));
                }
                match operation {
                    "write" => rule.access = content_access(),
                    // Dropping directory-entry rights also blocks rename or replacement.
                    "delete" if restrict => rule.access = entry_access(),
                    _ => return Err(invalid("unsupported file operation projection")),
                }
                condition.map_or_else(|| Ok(vec![Scope::new("/", true)?]), paths)?
            } else {
                paths(expr)?
            }
        }
        [Clause::Unless(expr)] if body.effect == Effect::Forbid => {
            rule.positive = false;
            paths(expr)?
        }
        _ => return Err(invalid("expected one static path condition")),
    };
    Ok(rule)
}

fn operation_condition(expr: &Expr) -> Option<(Option<&Expr>, &str)> {
    if let Some(operation) = write_operation_equality(expr) {
        return Some((None, operation));
    }
    let Expr::BinaryOp {
        op: BinaryOp::And,
        left,
        right,
    } = expr
    else {
        return None;
    };
    write_operation_equality(left)
        .map(|operation| (Some(right.as_ref()), operation))
        .or_else(|| {
            write_operation_equality(right).map(|operation| (Some(left.as_ref()), operation))
        })
}
