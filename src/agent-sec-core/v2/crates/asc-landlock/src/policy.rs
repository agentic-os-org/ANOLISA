//! Compile the supported Cedar file access rules to Landlock path grants.

use std::collections::{BTreeMap, BTreeSet};

use asc_os_permission_types::path_contains;
use cedar_policy::pst::{
    ActionConstraint, BinaryOp, EntityOrSlot, Expr, Literal, PatternElem, ResourceConstraint, Var,
};

use crate::{LandlockError, MAX_PATHS, invalid, validate_path};

#[derive(Clone, Debug, Eq, Ord, PartialEq, PartialOrd)]
pub(super) struct Scope {
    pub path: String,
    pub tree: bool,
}

impl Scope {
    pub(super) fn new(path: &str, tree: bool) -> Result<Self, LandlockError> {
        validate_path(path)?;
        Ok(Self {
            path: path.into(),
            tree,
        })
    }

    pub(super) fn contains(&self, other: &Self) -> bool {
        self == other || self.tree && path_contains(&self.path, &other.path)
    }
}

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub(super) struct Rights {
    pub read: bool,
    pub write: bool,
    pub execute: bool,
}

pub(super) fn only_non_file_actions(constraint: &ActionConstraint) -> bool {
    let ids = match constraint {
        ActionConstraint::Eq(id) => std::slice::from_ref(id),
        ActionConstraint::In(ids) if !ids.is_empty() => ids.as_slice(),
        _ => return false,
    };
    ids.iter().all(|id| {
        id.ty.to_string() == "SecCore::Action"
            && matches!(
                id.eid.as_str(),
                "process.spawn" | "network.use" | "network.send"
            )
    })
}

pub(super) fn may_control_execution(
    action: &ActionConstraint,
    resource: &ResourceConstraint,
) -> bool {
    let resource_type = match resource {
        ResourceConstraint::Is(ty) | ResourceConstraint::IsIn(ty, _) => Some(ty),
        ResourceConstraint::Eq(EntityOrSlot::Entity(id))
        | ResourceConstraint::In(EntityOrSlot::Entity(id)) => Some(&id.ty),
        _ => None,
    };
    let is_exec = |id: &cedar_policy::pst::EntityUID| {
        id.ty.to_string() == "SecCore::Action" && id.eid.as_str() == "file.exec"
    };
    resource_type.is_none_or(|ty| ty.to_string() == "SecCore::File")
        && match action {
            ActionConstraint::Any => true,
            ActionConstraint::Eq(id) => is_exec(id),
            ActionConstraint::In(ids) => ids.iter().any(is_exec),
        }
}

pub(super) fn actions(constraint: &ActionConstraint) -> Result<Rights, LandlockError> {
    let ids = match constraint {
        ActionConstraint::Eq(id) => std::slice::from_ref(id),
        ActionConstraint::In(ids) if !ids.is_empty() => ids.as_slice(),
        _ => {
            return Err(invalid(
                "expected explicit file.read, file.write or file.exec actions",
            ));
        }
    };
    let mut rights = Rights::default();
    for id in ids {
        if id.ty.to_string() != "SecCore::Action" {
            return Err(invalid("expected SecCore actions"));
        }
        match id.eid.as_str() {
            "file.read" => rights.read = true,
            "file.write" => rights.write = true,
            "file.exec" => rights.execute = true,
            action => return Err(invalid(format!("unsupported Landlock action: {action}"))),
        }
    }
    Ok(rights)
}

pub(super) fn paths(expr: &Expr) -> Result<Vec<Scope>, LandlockError> {
    let mut pending = vec![expr];
    let mut roots = BTreeMap::new();
    let mut descendants = BTreeSet::new();
    let mut terms = 0;
    while let Some(expr) = pending.pop() {
        if pending.len() + terms >= MAX_PATHS * 2 {
            return Err(invalid("too many paths in a Landlock condition"));
        }
        if let Expr::BinaryOp {
            op: BinaryOp::Or,
            left,
            right,
        } = expr
        {
            pending.extend([left.as_ref(), right.as_ref()]);
            continue;
        }
        terms += 1;
        if let Some(path) = exact_path(expr) {
            roots.insert(path, false);
        } else if let Some(path) = descendant_root(expr) {
            descendants.insert(path);
        } else {
            return Err(invalid(
                "expected a literal file path or a directory with its descendants",
            ));
        }
    }
    for path in descendants {
        let tree = roots.get_mut(path.as_str()).ok_or_else(|| {
            invalid("expected a literal file path or a directory with its descendants")
        })?;
        *tree = true;
    }
    if roots.len() > MAX_PATHS {
        return Err(invalid("too many paths in a Landlock condition"));
    }
    roots
        .into_iter()
        .map(|(path, tree)| Scope::new(path, tree))
        .collect()
}

fn is_resource_path(expr: &Expr) -> bool {
    matches!(expr, Expr::GetAttr { expr, attr } if attr == "path" && matches!(expr.as_ref(), Expr::Var(Var::Resource)))
}

/// Returns the literal in an equality condition on `resource.path`.
fn exact_path(expr: &Expr) -> Option<&str> {
    let Expr::BinaryOp {
        op: BinaryOp::Eq,
        left,
        right,
    } = expr
    else {
        return None;
    };
    match (left.as_ref(), right.as_ref()) {
        (field, Expr::Literal(Literal::String(path)))
        | (Expr::Literal(Literal::String(path)), field)
            if is_resource_path(field) =>
        {
            Some(path)
        }
        _ => None,
    }
}

/// A descendant pattern can be used only with a sibling equality for its root.
fn descendant_root(expr: &Expr) -> Option<String> {
    let Expr::Like { expr, pattern } = expr else {
        return None;
    };
    let (PatternElem::Wildcard, prefix) = pattern.split_last()? else {
        return None;
    };
    if !is_resource_path(expr) {
        return None;
    }
    let prefix: String = prefix
        .iter()
        .map(|part| match part {
            PatternElem::Char(ch) => Some(*ch),
            PatternElem::Wildcard => None,
        })
        .collect::<Option<_>>()?;
    if prefix == "/" {
        return Some(prefix);
    }
    prefix
        .strip_suffix('/')
        .filter(|root| *root != "/")
        .map(str::to_owned)
}

fn operation_field(expr: &Expr) -> bool {
    matches!(expr, Expr::GetAttr { expr, attr } if attr == "operation" &&
        matches!(expr.as_ref(), Expr::GetAttr { expr, attr } if attr == "input" && matches!(expr.as_ref(), Expr::Var(Var::Context))))
}

pub(super) fn write_operation_equality(expr: &Expr) -> Option<&str> {
    let Expr::BinaryOp {
        op: BinaryOp::Eq,
        left,
        right,
    } = expr
    else {
        return None;
    };
    let (field, value) = if matches!(left.as_ref(), Expr::Literal(_)) {
        (right, left)
    } else {
        (left, right)
    };
    match value.as_ref() {
        Expr::Literal(Literal::EntityUID(id))
            if operation_field(field) && id.ty.to_string() == "SecCore::WriteOperation" =>
        {
            Some(id.eid.as_str())
        }
        _ => None,
    }
}
