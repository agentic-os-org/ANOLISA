//! Select fixed HTTP methods while keeping the authored subject and request guards.

use std::sync::Arc;

use cedar_policy::pst::{BinaryOp, Clause, Effect, Expr, Literal, StaticPolicy};

use super::{MethodCoverage, Predicates, input_field, lower_predicates, method};
use crate::deployment::StatementTarget;
use crate::selection::{OperationBranch, SelectedStatement};

/// Select a credential grant for a Gateway target whose process selector is known.
#[must_use]
pub fn select_methods(rule: &StatementTarget) -> SelectedStatement {
    let Ok(residual) = rule.deployment_rule(None) else {
        return SelectedStatement::Undetermined;
    };
    // Verify every residual guard before claiming that a method set is disjoint.
    let Ok((_, methods, _)) =
        lower_predicates(residual.body().clauses(), &mut 0, MethodCoverage::Gateway)
    else {
        return SelectedStatement::Undetermined;
    };
    if methods.is_empty() {
        return SelectedStatement::Unrelated;
    }
    let mut branches = Vec::new();
    let body = rule.syntax.body();
    let mut clauses = body.clauses().clone();
    for (index, clause) in clauses.iter_mut().enumerate() {
        if let Clause::When(expr) = clause {
            narrow_set(expr, index, &mut Vec::new(), &mut branches);
        }
    }
    if branches.is_empty() {
        return SelectedStatement::Whole;
    }
    let Ok(body) = body.clone().try_with_clauses(clauses) else {
        return SelectedStatement::Undetermined;
    };
    match StaticPolicy::try_from(body) {
        Ok(fragment) => SelectedStatement::Fragment {
            cedar: fragment.to_string(),
            branches,
        },
        Err(_) => SelectedStatement::Undetermined,
    }
}

/// Keep a plain HTTP restriction for admission unless it cannot match any Gateway method.
#[must_use]
pub fn select_restriction(rule: &StatementTarget) -> SelectedStatement {
    if disjoint_restriction(&rule.syntax) {
        SelectedStatement::Unrelated
    } else {
        SelectedStatement::Undetermined
    }
}

pub(super) fn disjoint_restriction(rule: &StaticPolicy) -> bool {
    // Only verified process equalities may be removed before testing method coverage.
    if rule.body().effect != Effect::Forbid || super::annotated(rule) {
        return false;
    }
    let Ok((_, residual)) = crate::deployment::split_subject(rule) else {
        return false;
    };
    for clause in residual.body().clauses() {
        let (Clause::When(expr) | Clause::Unless(expr)) = clause;
        let Ok(disjoint) = disjoint_when(expr) else {
            return false;
        };
        if disjoint && matches!(clause, Clause::When(_)) {
            return true;
        }
    }
    false
}

// Ok means total on a Gateway request; true means false for every supported method.
fn disjoint_when(expr: &Expr) -> Result<bool, &'static str> {
    if let Expr::BinaryOp { op, left, right } = expr {
        match op {
            BinaryOp::And => return Ok(disjoint_when(left)? || disjoint_when(right)?),
            BinaryOp::Or => {
                let left = disjoint_when(left)?;
                let right = disjoint_when(right)?;
                return Ok(left && right);
            }
            _ => {}
        }
    }
    // These literal comparisons on required HTTP fields are total. Do not skip
    // an earlier unknown predicate: Cedar could encounter an error before the method test.
    let mut predicates = Predicates::default();
    predicates.consume(expr, MethodCoverage::Gateway)?;
    Ok(predicates.methods.as_ref().is_some_and(Vec::is_empty))
}

fn narrow_set(
    expr: &mut Arc<Expr>,
    clause: usize,
    path: &mut Vec<bool>,
    branches: &mut Vec<OperationBranch>,
) {
    let Expr::BinaryOp { op, left, right } = Arc::make_mut(expr) else {
        return;
    };
    match op {
        BinaryOp::And => {
            path.push(false);
            narrow_set(left, clause, path, branches);
            path.pop();
            path.push(true);
            narrow_set(right, clause, path, branches);
            path.pop();
        }
        BinaryOp::Contains if input_field(right, "method") => {
            let Expr::Set(values) = left.as_ref() else {
                return;
            };
            let retained: Vec<_> = values
                .iter()
                .enumerate()
                .filter_map(|(i, value)| {
                    let Expr::Literal(Literal::String(name)) = value.as_ref() else {
                        return None;
                    };
                    method(name).ok().map(|_| (i, name, Arc::clone(value)))
                })
                .collect();
            if retained.len() != values.len() {
                let mut members = Vec::new();
                for (index, name, value) in retained {
                    branches.push(OperationBranch {
                        clause,
                        path: path.clone(),
                        set_index: Some(index),
                        operation: name.to_string(),
                    });
                    members.push(value);
                }
                *left = Arc::new(Expr::Set(members));
            }
        }
        _ => {}
    }
}
