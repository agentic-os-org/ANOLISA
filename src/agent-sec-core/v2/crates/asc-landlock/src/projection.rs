//! Project a mixed Cedar policy onto static Landlock file rights.

#[cfg(test)]
mod tests;

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::Path;

use asc_policy_cedar::deployment::{SubjectSelector, split_subject};
use asc_policy_types::cedar::CedarPolicySource;
use cedar_policy::pst::{BinaryOp, Clause, Effect, Expr, ResourceConstraint, Template};
use landlock::{ABI, AccessFs, BitFlags};

use crate::policy::{
    Scope, actions, may_control_execution, only_non_file_actions, paths, write_operation_equality,
};
use crate::report::{Diagnostic, DiagnosticKind};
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

fn remove_access() -> BitFlags<AccessFs> {
    AccessFs::RemoveFile | AccessFs::RemoveDir
}

pub(super) struct Plan {
    pub access: BTreeMap<Scope, BitFlags<AccessFs>>,
    pub grant_ids: BTreeMap<Scope, BTreeSet<String>>,
    pub diagnostics: Vec<Diagnostic>,
    pub has_applicable_rules: bool,
    pub handles_execution: bool,
    pub exec_forbid: Option<String>,
}

impl Plan {
    fn record_exec_forbid(&mut self, body: &Template, rule: &Rule, executable: &Path) {
        // A restriction on a child can remove a whole directory grant. Only
        // show a forbid message for the executable the rule actually covers.
        if body.effect == Effect::Forbid
            && rule.access.contains(AccessFs::Execute)
            && rule.positive
                == rule.scopes.iter().any(|scope| {
                    executable == Path::new(&scope.path)
                        || (scope.tree && executable.starts_with(&scope.path))
                })
        {
            let message = body
                .annotations
                .iter()
                .find(|(name, _)| name.as_str() == "message")
                .map(|(_, text)| text.trim());
            if self.exec_forbid.is_none() || message.is_some() {
                self.exec_forbid = Some(message.unwrap_or_default().to_owned());
            }
        }
    }

    fn record(&mut self, kind: DiagnosticKind, statement_id: &str, reason: impl Into<String>) {
        self.diagnostics
            .push(Diagnostic::new(kind, statement_id, reason));
    }

    fn add_grants(&mut self, statements: &[Statement<'_>], handled: BitFlags<AccessFs>) {
        for (name, access, directories_only) in [
            ("read", read_access(), false),
            ("execute", AccessFs::Execute.into(), false),
            ("write content", content_access(), false),
            (
                "create or reparent",
                entry_access() & !remove_access(),
                true,
            ),
            ("remove", remove_access(), true),
            ("device ioctl", AccessFs::IoctlDev.into(), true),
        ] {
            let access = access & handled;
            if access.is_empty() {
                continue;
            }
            for grant in grants(statements, name, access, directories_only, self) {
                let access = if grant.tree {
                    access
                } else if grant.path == "/dev/null" {
                    access & (AccessFs::ReadFile | AccessFs::WriteFile | AccessFs::IoctlDev)
                } else {
                    access & (content_access() | AccessFs::ReadFile | AccessFs::Execute)
                };
                *self.access.entry(grant.clone()).or_default() |= access;
            }
        }
        // Several Cedar permits can contribute to one path rule. Preserve
        // their IDs for diagnostics that can only be produced at pin time.
        for permit in statements.iter().filter(|stmt| !stmt.restrict) {
            for scope in &permit.rule.scopes {
                if self
                    .access
                    .get(scope)
                    .is_some_and(|rights| rights.intersects(permit.rule.access))
                {
                    self.grant_ids
                        .entry(scope.clone())
                        .or_default()
                        .insert(permit.label.to_owned());
                }
            }
        }
    }
}

fn launch_mismatch(
    subject: SubjectSelector,
    is_cosh: bool,
    executable: &Path,
    uid: u32,
    label: &str,
) -> Result<Option<&'static str>, LandlockError> {
    let SubjectSelector::Process {
        agent_type,
        owner_uid,
    } = subject
    else {
        // Only ActPlane can verify a cgroup at the point of a file operation.
        return Ok(Some("cgroup identity cannot be verified at launch"));
    };
    if !is_cosh {
        return Err(invalid(format!(
            "Cedar statement {label}: cannot verify agentType for {}",
            executable.display()
        )));
    }
    Ok(
        (agent_type != "cosh" || owner_uid.is_some_and(|owner| owner != uid))
            .then_some("subject does not match the launch"),
    )
}

pub(super) fn compile(
    source: &CedarPolicySource,
    executable: &Path,
    uid: u32,
    handled: BitFlags<AccessFs>,
) -> Result<Plan, LandlockError> {
    let syntax = asc_policy_cedar::pst(source)?;
    let is_cosh = ["/usr/bin/cosh", "/usr/local/bin/cosh"]
        .iter()
        .filter_map(|path| fs::canonicalize(path).ok())
        .any(|path| path == executable);
    let mut plan = Plan {
        access: BTreeMap::new(),
        grant_ids: BTreeMap::new(),
        diagnostics: Vec::new(),
        has_applicable_rules: false,
        handles_execution: false,
        exec_forbid: None,
    };
    let mut statements = Vec::new();
    let mut total_paths = 0;
    let mut grantable = handled;
    for (id, statement) in &syntax.policies {
        let body = statement.body();
        let label = body
            .annotations
            .iter()
            .find(|(name, _)| name.as_str() == "id")
            .map_or_else(|| id.0.as_str(), |(_, value)| value.as_str());
        if only_non_file_actions(&body.action) {
            plan.record(DiagnosticKind::OutOfScope, label, "skipped non-file action");
            continue;
        }
        let (subject, residual) = split_subject(statement)?;
        if let Some(subject) = subject
            && let Some(reason) = launch_mismatch(subject, is_cosh, executable, uid, label)?
        {
            plan.record(DiagnosticKind::NotApplicable, label, reason);
            continue;
        }
        // An applicable execution statement must never fall back to ambient
        // execution merely because its predicate cannot be represented.
        let controls_execution = may_control_execution(&body.action, &body.resource);
        plan.handles_execution |= controls_execution;
        let guarded = body
            .annotations
            .keys()
            .any(|name| !matches!(name.as_str(), "id" | "message"));
        let restrict = body.effect == Effect::Forbid || guarded;
        let rule = match lower(residual.body(), restrict, handled) {
            Ok(rule) => rule,
            Err(error) => {
                let (kind, reason) = match (controls_execution, restrict) {
                    (true, true) => {
                        grantable &= !AccessFs::Execute;
                        (
                            DiagnosticKind::Unenforced,
                            "cannot project execution restriction; withholding all execution grants",
                        )
                    }
                    (true, false) => (
                        DiagnosticKind::Unenforced,
                        "cannot project execution grant; withholding this grant",
                    ),
                    (false, true) => (DiagnosticKind::Unenforced, "skipped restriction"),
                    (false, false) => (DiagnosticKind::SkippedGrant, "skipped grant"),
                };
                plan.record(kind, label, format!("{reason}: {error}"));
                continue;
            }
        };
        total_paths += rule.scopes.len();
        if total_paths > MAX_PATHS {
            return Err(invalid("too many Landlock projection paths"));
        }
        if guarded {
            plan.record(
                DiagnosticKind::Narrowed,
                label,
                "runtime advice unavailable; withholding matching grants",
            );
        }
        if rule.skips_setattr {
            plan.record(
                DiagnosticKind::Unenforced,
                label,
                "skipped setattr restriction; Landlock cannot enforce metadata changes",
            );
        }
        plan.record_exec_forbid(body, &rule, executable);
        statements.push(Statement {
            label,
            restrict,
            guarded,
            rule,
        });
    }
    plan.has_applicable_rules = !statements.is_empty();
    plan.add_grants(&statements, grantable);
    Ok(plan)
}

struct Statement<'a> {
    label: &'a str,
    restrict: bool,
    guarded: bool,
    rule: Rule,
}

fn grants<'a>(
    statements: &'a [Statement<'_>],
    name: &str,
    access: BitFlags<AccessFs>,
    directories_only: bool,
    plan: &mut Plan,
) -> BTreeSet<&'a Scope> {
    let relevant = statements
        .iter()
        .filter(|stmt| stmt.rule.access.intersects(access));
    let restrictions: Vec<_> = relevant.clone().filter(|stmt| stmt.restrict).collect();
    let mut permits: BTreeSet<_> = relevant
        .filter(|stmt| !stmt.restrict)
        .flat_map(|stmt| &stmt.rule.scopes)
        .filter(|scope| {
            !directories_only
                || scope.tree
                || (access == AccessFs::IoctlDev && scope.path == "/dev/null")
        })
        .collect();
    permits.retain(|grant| {
        for restriction in &restrictions {
            let overlap = restriction.rule.overlap(grant);
            if overlap == Overlap::Covered {
                return false;
            }
            // Best-effort can retain broad ordinary reads. Write and advice
            // conflicts always use the narrower effective policy.
            if overlap == Overlap::Partial && (access != read_access() || restriction.guarded) {
                plan.record(
                    DiagnosticKind::Narrowed,
                    restriction.label,
                    format!(
                        "withheld {name} grant at {} to preserve a path restriction",
                        grant.path
                    ),
                );
                return false;
            }
        }
        true
    });
    let unenforced: Vec<bool> = restrictions
        .iter()
        .map(|restriction| {
            permits
                .iter()
                .any(|grant| restriction.rule.overlap(grant) == Overlap::Partial)
                || !permits.is_empty()
        })
        .collect();
    // Path rules cannot rule out other names for the same inode. An
    // execution restriction that only yields an alias warning would leave the
    // forbidden program reachable through the retained grant.
    let withhold_execution =
        access == BitFlags::from(AccessFs::Execute) && unenforced.iter().any(|item| *item);
    if withhold_execution {
        permits.clear();
    }
    for (restriction, unenforced) in restrictions.into_iter().zip(unenforced) {
        let label = restriction.label;
        let paths = restriction
            .rule
            .scopes
            .iter()
            .map(|scope| scope.path.as_str())
            .collect::<Vec<_>>()
            .join(", ");
        let qualifier = if restriction.rule.positive {
            "at"
        } else {
            "outside"
        };
        if withhold_execution && unenforced {
            plan.record(
                DiagnosticKind::Unenforced,
                label,
                format!(
                    "{name} restriction {qualifier} {paths} not enforced; withholding all execution grants"
                ),
            );
        } else if let Some(grant) = permits
            .iter()
            .find(|grant| restriction.rule.overlap(grant) == Overlap::Partial)
        {
            plan.record(
                DiagnosticKind::Unenforced,
                label,
                format!(
                    "{name} restriction {qualifier} {paths} not enforced; retained grant at {}",
                    grant.path
                ),
            );
        } else if !permits.is_empty() {
            // The strict launcher cannot guarantee disjoint inode grants from path names.
            plan.record(
                DiagnosticKind::Unenforced,
                label,
                format!(
                    "excluded {name} grants {qualifier} {paths}; access through filesystem aliases is not ruled out"
                ),
            );
        } else {
            plan.record(
                DiagnosticKind::Mapped,
                label,
                format!("{name} restriction {qualifier} {paths} is covered by default denial"),
            );
        }
    }
    permits
}

#[derive(PartialEq, Eq)]
enum Overlap {
    Covered,
    Partial,
    Disjoint,
}

struct Rule {
    access: BitFlags<AccessFs>,
    positive: bool,
    scopes: Vec<Scope>,
    skips_setattr: bool,
}

impl Rule {
    fn overlap(&self, grant: &Scope) -> Overlap {
        if self.scopes.iter().any(|scope| scope.contains(grant)) {
            return if self.positive {
                Overlap::Covered
            } else {
                Overlap::Disjoint
            };
        }
        if self.scopes.iter().any(|scope| grant.contains(scope)) {
            return Overlap::Partial;
        }
        if self.positive {
            Overlap::Disjoint
        } else {
            Overlap::Covered
        }
    }
}

fn lower(
    body: &Template,
    restrict: bool,
    handled: BitFlags<AccessFs>,
) -> Result<Rule, LandlockError> {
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
    let mut access = BitFlags::empty();
    if rights.read {
        access |= read_access();
    }
    if rights.write {
        access |= handled & !(read_access() | AccessFs::Execute);
    }
    if rights.execute {
        access |= AccessFs::Execute;
    }
    let mut rule = Rule {
        access,
        positive: true,
        scopes: Vec::new(),
        skips_setattr: restrict && rights.write && operation.is_none(),
    };
    rule.scopes = match clauses.as_slice() {
        [] => vec![Scope::new("/", true)?],
        [Clause::When(expr)] => {
            if let Some((condition, operation)) = operation {
                if rights.read || rights.execute || !rights.write {
                    return Err(invalid("operation predicates require file.write"));
                }
                match operation {
                    "write" => rule.access = content_access(),
                    // A rename or replacement also requires the relevant remove right.
                    "delete" if restrict => rule.access = remove_access(),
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
    rule.access &= handled;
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
