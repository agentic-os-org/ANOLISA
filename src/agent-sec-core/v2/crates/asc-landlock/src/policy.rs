//! Compile the supported Cedar file access rules to Landlock path grants.

use asc_os_permission_types::path_contains;
use cedar_policy::pst::{ActionConstraint, BinaryOp, Effect, Expr, Literal, PatternElem, Var};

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
}

#[derive(Default)]
pub(super) struct Constraints {
    permits: Vec<Scope>,
    forbids: Vec<Scope>,
    complement: bool,
}

impl Constraints {
    pub(super) fn apply(&mut self, effect: Effect, positive: bool, scopes: &[Scope]) {
        match (effect, positive) {
            (Effect::Permit, _) => self.permits.extend_from_slice(scopes),
            (Effect::Forbid, true) => self.forbids.extend_from_slice(scopes),
            (Effect::Forbid, false) => self.complement = true,
        }
    }

    pub(super) fn grants(mut self, directories_only: bool) -> Result<Vec<Scope>, LandlockError> {
        self.permits.retain(|permit| {
            (!directories_only || permit.tree)
                && !self.forbids.iter().any(|forbid| forbid.contains(permit))
        });

        // A pathname denial cannot be subtracted from inode grants. Even
        // distinct paths can name the same object now or later.
        if !self.permits.is_empty() && (self.complement || !self.forbids.is_empty()) {
            return Err(invalid(
                "Landlock cannot enforce path exclusions alongside grants for the same access",
            ));
        }
        Ok(self.permits)
    }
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

pub(super) fn actions(constraint: &ActionConstraint) -> Result<Rights, LandlockError> {
    let ids = match constraint {
        ActionConstraint::Eq(id) => std::slice::from_ref(id),
        ActionConstraint::In(ids) if !ids.is_empty() => ids.as_slice(),
        _ => return Err(invalid("expected explicit file.read or file.write actions")),
    };
    let mut rights = Rights::default();
    for id in ids {
        if id.ty.to_string() != "SecCore::Action" {
            return Err(invalid("expected SecCore actions"));
        }
        match id.eid.as_str() {
            "file.read" => rights.read = true,
            "file.write" => rights.write = true,
            action => return Err(invalid(format!("unsupported Landlock action: {action}"))),
        }
    }
    Ok(rights)
}

pub(super) fn paths(expr: &Expr) -> Result<Vec<Scope>, LandlockError> {
    let mut pending = vec![expr];
    let mut scopes = Vec::new();
    while let Some(expr) = pending.pop() {
        if pending.len() + scopes.len() >= MAX_PATHS {
            return Err(invalid("too many paths in a Landlock condition"));
        }
        if let Some(path) = directory_tree_root(expr) {
            scopes.push(Scope::new(path, true)?);
        } else if let Some(path) = exact_path(expr) {
            scopes.push(Scope::new(path, false)?);
        } else if let Expr::BinaryOp {
            op: BinaryOp::Or,
            left,
            right,
        } = expr
        {
            pending.extend([left.as_ref(), right.as_ref()]);
        } else {
            return Err(invalid(
                "expected a literal file path or a directory with its descendants",
            ));
        }
    }
    Ok(scopes)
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

/// Returns the root of a condition matching a path and all its descendants.
/// The equality for the root is required in addition to the descendant pattern.
fn directory_tree_root(expr: &Expr) -> Option<&str> {
    let Expr::BinaryOp {
        op: BinaryOp::Or,
        left,
        right,
    } = expr
    else {
        return None;
    };
    directory_pair(left, right).or_else(|| directory_pair(right, left))
}

fn directory_pair<'a>(root: &'a Expr, children: &Expr) -> Option<&'a str> {
    let path = exact_path(root)?;
    let Expr::Like { expr, pattern } = children else {
        return None;
    };
    let (PatternElem::Wildcard, prefix) = pattern.split_last()? else {
        return None;
    };
    let expected = path.chars().chain((path != "/").then_some('/'));
    let actual = prefix.iter().map(|part| match part {
        PatternElem::Char(ch) => Some(*ch),
        PatternElem::Wildcard => None,
    });
    (is_resource_path(expr) && actual.eq(expected.map(Some))).then_some(path)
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
