//! Canonicalizes supported task rules after admission. These transformations also run during CLI
//! reconstruction, so a candidate stays tied to the original model draft.

use asc_policy_cedar::deployment::header_may_match;
use cedar_policy::{Effect, Policy, PolicySet};
use cedar_policy_core::parser::{Node, cst, text_to_cst};
use serde_json::Value;

use crate::PolicyError;
use crate::policy_validation::path_literals;

const READ: &str = "file.read";
const WRITE: &str = "file.write";

pub(crate) fn normalize(text: &str, policies: &PolicySet) -> Result<String, PolicyError> {
    let mut protection = Vec::new();
    for policy in policies
        .policies()
        .filter(|policy| policy.effect() == Effect::Forbid)
    {
        let est = policy.to_json().map_err(|_| PolicyError::Encoding)?;
        if is_file_rule(&est, READ)
            && let Some(paths) = predicate(&est).and_then(paths)
        {
            protection.push((est["principal"].clone(), paths));
        }
    }
    let syntax = text_to_cst::parse_policies(text).map_err(|_| PolicyError::Syntax)?;
    let nodes = syntax.as_inner().ok_or(PolicyError::Syntax)?;
    let mut normalized = text.to_owned();
    for node in nodes.0.iter().rev() {
        let span = node.loc().ok_or(PolicyError::Syntax)?;
        let range = span.start()..span.end();
        let policy = Policy::parse(None, &text[range.clone()]).map_err(|_| PolicyError::Syntax)?;
        let est = policy.to_json().map_err(|_| PolicyError::Encoding)?;
        check_spawn_invocation(&policy, &est)?;

        let Some(body) = predicate(&est) else {
            continue;
        };
        let predicates = if is_file_rule(&est, WRITE) && est["effect"] == "forbid" {
            normalize_operations(body)?
        } else if is_file_rule(&est, READ)
            && est["effect"] == "permit"
            && policy.annotation("advice").is_none()
            && (whole_filesystem(body) || redundant_read_exclusion(&est, body, &protection))
        {
            Some(vec![
                r#"resource.path == "/" || resource.path like "/*""#.into(),
            ])
        } else {
            None
        };
        if let Some(predicates) = predicates {
            let Some(cst::Policy::Policy(syntax)) = node.as_inner() else {
                return Err(PolicyError::Syntax);
            };
            let body = syntax
                .conds
                .first()
                .and_then(Node::as_inner)
                .and_then(|condition| condition.expr.as_ref())
                .and_then(Node::loc)
                .ok_or(PolicyError::Syntax)?;
            let prefix = &text[span.start()..body.start()];
            let suffix = &text[body.end()..span.end()];
            let rules = predicates
                .iter()
                .map(|expr| format!("{prefix}{expr}{suffix}"))
                .collect::<Vec<_>>();
            normalized.replace_range(range, &rules.join("\n\n"));
        }
    }
    Ok(normalized)
}

fn action(rule: &Value) -> Option<&str> {
    (rule["action"]["op"] == "==" && rule["action"]["entity"]["type"] == "SecCore::Action")
        .then(|| rule["action"]["entity"]["id"].as_str())
        .flatten()
}

fn is_file_rule(rule: &Value, name: &str) -> bool {
    action(rule) == Some(name)
        && rule["resource"]["op"] == "is"
        && rule["resource"]["entity_type"] == "SecCore::File"
}

fn predicate(rule: &Value) -> Option<&Value> {
    let [condition] = rule["conditions"].as_array()?.as_slice() else {
        return None;
    };
    (condition["kind"] == "when").then_some(&condition["body"])
}

fn resource_field(expr: &Value, field: &str) -> bool {
    expr["."]["attr"] == field && expr["."]["left"]["Var"] == "resource"
}

fn check_spawn_invocation(policy: &Policy, rule: &Value) -> Result<(), PolicyError> {
    if policy.effect() != Effect::Permit
        || !header_may_match(
            &policy.action_constraint(),
            &policy.resource_constraint(),
            &["process.spawn"],
            "SecCore::Process",
        )
    {
        return Ok(());
    }

    // Cedar requires every when to be true and every unless to be false.
    let clauses = rule["conditions"].as_array().ok_or(PolicyError::Encoding)?;
    if clauses
        .iter()
        .any(|clause| uses_resolved_program(&clause["body"]))
        && !clauses
            .iter()
            .any(|clause| invocation_is_named(&clause["body"], clause["kind"] == "when"))
    {
        return Err(PolicyError::TaskProgram);
    }
    Ok(())
}

fn uses_resolved_program(expr: &Value) -> bool {
    if expr["."]["attr"] == "resolved_program" {
        return true;
    }
    match expr {
        Value::Object(fields) => fields.values().any(uses_resolved_program),
        Value::Array(values) => values.iter().any(uses_resolved_program),
        _ => false,
    }
}

fn invocation_is_named(expr: &Value, truth: bool) -> bool {
    if let Some(not) = expr.get("!") {
        return invocation_is_named(&not["arg"], !truth);
    }

    // One named invocation suffices when both operands are required. If either
    // operand can satisfy the condition, each needs its own invocation guard.
    let (both, either) = if truth { ("&&", "||") } else { ("||", "&&") };
    if let Some(branch) = expr.get(both) {
        return invocation_is_named(&branch["left"], truth)
            || invocation_is_named(&branch["right"], truth);
    }
    if let Some(branch) = expr.get(either) {
        return invocation_is_named(&branch["left"], truth)
            && invocation_is_named(&branch["right"], truth);
    }

    let comparison = &expr[if truth { "==" } else { "!=" }];
    [("left", "right"), ("right", "left")]
        .into_iter()
        .any(|(a, b)| {
            resource_field(&comparison[a], "program") && comparison[b]["Value"].is_string()
        })
}

#[derive(PartialEq, Eq)]
struct Paths {
    exact: Vec<String>,
    subtrees: Vec<String>,
}

fn paths(expr: &Value) -> Option<Paths> {
    let (mut exact, mut subtrees) = (Vec::new(), Vec::new());
    if !path_literals(expr, &mut exact, &mut subtrees) {
        return None;
    }
    exact.sort_unstable();
    exact.dedup();
    subtrees.sort_unstable();
    subtrees.dedup();
    Some(Paths { exact, subtrees })
}

fn whole_filesystem(expr: &Value) -> bool {
    paths(expr).is_some_and(|scope| scope.exact == ["/"] && scope.subtrees == ["/"])
}

fn redundant_read_exclusion(rule: &Value, body: &Value, protection: &[(Value, Paths)]) -> bool {
    let mut excluded = body.get("!").map(|not| &not["arg"]);
    if let Some(and) = body.get("&&") {
        excluded = [("left", "right"), ("right", "left")]
            .into_iter()
            .find_map(|(a, b)| {
                whole_filesystem(&and[a])
                    .then(|| and[b].get("!").map(|not| &not["arg"]))
                    .flatten()
            });
    }
    // The separate forbid still takes precedence for the whole excluded scope. With no explicit
    // root guard the emitted permit also restricts requests to absolute paths.
    excluded.and_then(paths).is_some_and(|excluded| {
        protection
            .iter()
            .any(|(principal, scope)| principal == &rule["principal"] && scope == &excluded)
    })
}

fn operation(expr: &Value) -> Option<&str> {
    let eq = expr.get("==")?;
    [("left", "right"), ("right", "left")]
        .into_iter()
        .find_map(|(a, b)| {
            let input = &eq[a]["."];
            let entity = &eq[b]["Value"]["__entity"];
            (input["attr"] == "operation"
                && input["left"]["."]["attr"] == "input"
                && input["left"]["."]["left"]["Var"] == "context"
                && entity["type"] == "SecCore::WriteOperation")
                .then(|| entity["id"].as_str())
                .flatten()
        })
}

fn operations<'a>(expr: &'a Value, values: &mut Vec<&'a str>) -> bool {
    if let Some(or) = expr.get("||") {
        return operations(&or["left"], values) && operations(&or["right"], values);
    }
    if let Some(op) = operation(expr) {
        values.push(op);
        return true;
    }
    false
}

fn normalize_operations(expr: &Value) -> Result<Option<Vec<String>>, PolicyError> {
    let Some(and) = expr.get("&&") else {
        return Ok(None);
    };
    let pairs = [(&and["left"], &and["right"]), (&and["right"], &and["left"])];
    for (scope, condition) in pairs {
        let mut ops = Vec::new();
        if condition.get("||").is_none() || !operations(condition, &mut ops) {
            continue;
        }
        let Some(scope) = path_predicate(scope)? else {
            continue;
        };
        // These pure path and operation predicates distribute across separate forbids.
        ops.sort_unstable_by_key(|op| (*op != "write", *op));
        ops.dedup();
        let split = ops
            .into_iter()
            .map(|op| {
                let op = serde_json::to_string(op).map_err(|_| PolicyError::Encoding)?;
                Ok(format!(
                    "{scope} && context.input.operation == SecCore::WriteOperation::{op}"
                ))
            })
            .collect::<Result<Vec<_>, _>>()?;
        return Ok(Some(split));
    }
    Ok(None)
}

fn path_predicate(expr: &Value) -> Result<Option<String>, PolicyError> {
    fn terms(expr: &Value, output: &mut Vec<String>) -> Result<bool, PolicyError> {
        if let Some(or) = expr.get("||") {
            return Ok(terms(&or["left"], output)? && terms(&or["right"], output)?);
        }
        let (mut exact, mut trees) = (Vec::new(), Vec::new());
        if !path_literals(expr, &mut exact, &mut trees) {
            return Ok(false);
        }
        if let [path] = exact.as_slice() {
            let path = serde_json::to_string(path).map_err(|_| PolicyError::Encoding)?;
            output.push(format!("resource.path == {path}"));
        } else if let [tree] = trees.as_slice() {
            let mut prefix = serde_json::to_string(tree).map_err(|_| PolicyError::Encoding)?;
            prefix.pop();
            let separator = if tree == "/" { "" } else { "/" };
            let prefix = prefix.replace('*', "\\*");
            output.push(format!(r#"resource.path like {prefix}{separator}*""#));
        }
        Ok(true)
    }
    let mut output = Vec::new();
    if !terms(expr, &mut output)? {
        return Ok(None);
    }
    Ok(match output.len() {
        0 => None,
        1 => output.pop(),
        _ => Some(format!("({})", output.join(" || "))),
    })
}
