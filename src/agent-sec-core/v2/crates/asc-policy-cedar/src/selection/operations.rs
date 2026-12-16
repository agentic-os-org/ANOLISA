//! Project explicit alternatives on file.write's required, typed operation field.

use std::sync::Arc;

use cedar_policy::pst::{ActionConstraint, BinaryOp, Clause, Expr, Literal, StaticPolicy, Var};

use super::{OperationBranch, SelectedStatement};

pub(super) fn file_write(rule: &StaticPolicy) -> bool {
    let matches = |id: &cedar_policy::pst::EntityUID| {
        id.ty.to_string() == "SecCore::Action" && id.eid == "file.write"
    };
    match &rule.body().action {
        ActionConstraint::Eq(id) => matches(id),
        ActionConstraint::In(ids) => !ids.is_empty() && ids.iter().all(matches),
        ActionConstraint::Any => false,
    }
}

fn operation_field(expr: &Expr) -> bool {
    matches!(expr, Expr::GetAttr { expr, attr } if attr == "operation" &&
        matches!(expr.as_ref(), Expr::GetAttr { expr, attr } if attr == "input" && matches!(expr.as_ref(), Expr::Var(Var::Context))))
}

fn operation_name(expr: &Expr) -> Option<&str> {
    match expr {
        Expr::Literal(Literal::EntityUID(id)) if id.ty.to_string() == "SecCore::WriteOperation" => {
            Some(id.eid.as_str())
        }
        _ => None,
    }
}

// A computed set member may fail evaluation even when another member matches.
fn alternatives(expr: &Expr) -> Option<&[Arc<Expr>]> {
    let Expr::BinaryOp { op, left, right } = expr else {
        return None;
    };
    let values = match op {
        BinaryOp::Eq if operation_field(left) => std::slice::from_ref(right),
        BinaryOp::Eq if operation_field(right) => std::slice::from_ref(left),
        BinaryOp::Contains if operation_field(right) => {
            let Expr::Set(values) = left.as_ref() else {
                return None;
            };
            values
        }
        _ => return None,
    };
    values
        .iter()
        .all(|value| operation_name(value).is_some())
        .then_some(values)
}

fn branch(expr: &Expr, clause: usize, path: &[bool], index: usize, name: &str) -> OperationBranch {
    let membership = matches!(
        expr,
        Expr::BinaryOp {
            op: BinaryOp::Contains,
            ..
        }
    );
    OperationBranch {
        clause,
        path: path.to_vec(),
        set_index: membership.then_some(index),
        operation: name.into(),
    }
}

fn uses_operation(expr: &Expr) -> bool {
    expr.reduce(
        &|node| operation_field(node).then_some(true),
        &|a, b| a || b,
        false,
    )
}

// Only claim totality for the fields the file.write request guarantees or a
// principal attribute just checked with `has`. Keep other predicates intact.
fn guaranteed(expr: &Expr) -> bool {
    fn attr_on(expr: &Expr, var: &Var, name: &str) -> bool {
        matches!(expr, Expr::GetAttr { expr, attr } if attr == name && matches!(expr.as_ref(), Expr::Var(v) if v == var))
    }
    fn guarded(expr: &Expr, guard: &Expr) -> bool {
        let Expr::HasAttr { expr: base, attrs } = guard else {
            return false;
        };
        if !matches!(base.as_ref(), Expr::Var(Var::Principal)) || attrs.len() != 1 {
            return false;
        }
        matches!(expr, Expr::BinaryOp {op: BinaryOp::Eq, left, right}
            if attr_on(left, &Var::Principal, &attrs.head) && matches!(right.as_ref(), Expr::Literal(_))
                || attr_on(right, &Var::Principal, &attrs.head) && matches!(left.as_ref(), Expr::Literal(_)))
    }
    match expr {
        Expr::Literal(_) => true,
        Expr::HasAttr { expr, .. } => matches!(expr.as_ref(), Expr::Var(Var::Principal)),
        Expr::GetAttr { .. } => attr_on(expr, &Var::Resource, "path") || operation_field(expr),
        Expr::Like { expr, .. } => attr_on(expr, &Var::Resource, "path"),
        Expr::BinaryOp {
            op: BinaryOp::Eq | BinaryOp::Or,
            left,
            right,
        } => guaranteed(left) && guaranteed(right),
        Expr::BinaryOp {
            op: BinaryOp::And,
            left,
            right,
        } => guaranteed(left) && (guaranteed(right) || guarded(right, left)),
        _ => false,
    }
}

struct Projected {
    // None denotes a discarded, definitely-false arm for the allowed operations.
    expr: Option<Arc<Expr>>,
    // Every successful evaluation of the source entails an explicit operation.
    bounded: bool,
    // Evaluating this subtree cannot encounter an optional field or other Cedar error.
    total: bool,
}

struct Projector<'a> {
    allowed: &'a [&'a str],
    branches: Vec<OperationBranch>,
    removed: bool,
}

impl Projector<'_> {
    fn visit(
        &mut self,
        expr: &Arc<Expr>,
        clause: usize,
        path: &mut Vec<bool>,
    ) -> Option<Projected> {
        if let Some(values) = alternatives(expr) {
            let mut kept = Vec::new();
            for (index, value) in values.iter().enumerate() {
                let name = operation_name(value)?;
                if self.allowed.contains(&name) {
                    self.branches.push(branch(expr, clause, path, index, name));
                    kept.push(Arc::clone(value));
                }
            }
            self.removed |= kept.len() != values.len();
            let retained = if kept.is_empty() {
                None
            } else if kept.len() == values.len() {
                Some(Arc::clone(expr))
            } else if let Expr::BinaryOp {
                op: BinaryOp::Contains,
                right,
                ..
            } = expr.as_ref()
            {
                Some(Arc::new(Expr::BinaryOp {
                    op: BinaryOp::Contains,
                    left: Arc::new(Expr::Set(kept)),
                    right: Arc::clone(right),
                }))
            } else {
                return None;
            };
            return Some(Projected {
                expr: retained,
                bounded: true,
                total: true,
            });
        }
        if let Expr::BinaryOp {
            op: op @ (BinaryOp::And | BinaryOp::Or),
            left,
            right,
        } = expr.as_ref()
        {
            let before = self.branches.len();
            path.push(false);
            let a = self.visit(left, clause, path)?;
            path.pop();
            let and = matches!(op, BinaryOp::And);
            // A discarded left operand is total and false for every selected operation.
            if and && a.expr.is_none() {
                return Some(a);
            }
            path.push(true);
            let b = self.visit(right, clause, path)?;
            path.pop();
            let bounded = if and {
                a.bounded || b.bounded
            } else {
                a.bounded && b.bounded
            };
            let total = (a.total && b.total) || guaranteed(expr);
            let projected = match (a.expr, b.expr) {
                (Some(left), Some(right)) => Some(Arc::new(Expr::BinaryOp {
                    op: *op,
                    left,
                    right,
                })),
                (Some(_), None) if and && !a.total => return None,
                (_, None) if and => None,
                (left, right) => left.or(right),
            };
            if projected.is_none() {
                self.branches.truncate(before);
            }
            return Some(Projected {
                expr: projected,
                bounded,
                total,
            });
        }
        // Negation and computed operation expressions need whole-rule evaluation.
        (!uses_operation(expr)).then(|| Projected {
            expr: Some(Arc::clone(expr)),
            bounded: false,
            total: guaranteed(expr),
        })
    }
}

pub(super) fn branches(rule: &StaticPolicy) -> Vec<OperationBranch> {
    fn collect(expr: &Expr, index: usize, path: &mut Vec<bool>, output: &mut Vec<OperationBranch>) {
        if let Some(values) = alternatives(expr) {
            for (element, value) in values.iter().enumerate() {
                if let Some(name) = operation_name(value) {
                    output.push(branch(expr, index, path, element, name));
                }
            }
        } else if let Expr::BinaryOp {
            op: BinaryOp::And | BinaryOp::Or,
            left,
            right,
        } = expr
        {
            path.push(false);
            collect(left, index, path, output);
            path.pop();
            path.push(true);
            collect(right, index, path, output);
            path.pop();
        }
    }
    let mut output = Vec::new();
    if crate::file_protection::only_file_write(rule) {
        for (i, clause) in rule.body().clauses().iter().enumerate() {
            if let Clause::When(expr) = clause {
                collect(expr, i, &mut Vec::new(), &mut output);
            }
        }
    }
    output
}

pub(crate) enum WriteProjection {
    Whole,
    Undetermined,
    Unrelated,
    Fragment {
        policy: Box<StaticPolicy>,
        branches: Vec<OperationBranch>,
    },
}

impl From<WriteProjection> for SelectedStatement {
    fn from(projection: WriteProjection) -> Self {
        match projection {
            WriteProjection::Whole => Self::Whole,
            WriteProjection::Undetermined => Self::Undetermined,
            WriteProjection::Unrelated => Self::Unrelated,
            WriteProjection::Fragment { policy, branches } => Self::Fragment {
                cedar: policy.to_string(),
                branches,
            },
        }
    }
}

// Callers establish that only file.write can reach their execution view.
pub(crate) fn project_write(rule: &StaticPolicy, allowed: &[&str]) -> WriteProjection {
    let mut projector = Projector {
        allowed,
        branches: Vec::new(),
        removed: false,
    };
    let mut bounded = false;
    let mut prior_total = true;
    let mut clauses = Vec::new();
    for (index, clause) in rule.body().clauses().iter().enumerate() {
        match clause {
            Clause::When(expr) => {
                let Some(projected) = projector.visit(expr, index, &mut Vec::new()) else {
                    return WriteProjection::Undetermined;
                };
                bounded |= projected.bounded;
                let total = projected.total;
                match projected.expr {
                    Some(expr) => clauses.push(Clause::When(expr)),
                    None if prior_total => return WriteProjection::Unrelated,
                    None => return WriteProjection::Undetermined,
                }
                prior_total &= total;
            }
            Clause::Unless(expr) if uses_operation(expr) => return WriteProjection::Undetermined,
            Clause::Unless(expr) => {
                prior_total &= guaranteed(expr);
                clauses.push(clause.clone());
            }
        }
    }
    if !bounded {
        return WriteProjection::Undetermined;
    }
    if !projector.removed {
        return WriteProjection::Whole;
    }
    let Ok(body) = rule.body().clone().try_with_clauses(clauses) else {
        return WriteProjection::Undetermined;
    };
    match StaticPolicy::try_from(body) {
        Ok(fragment) => WriteProjection::Fragment {
            policy: Box::new(fragment),
            branches: projector.branches,
        },
        Err(_) => WriteProjection::Undetermined,
    }
}
