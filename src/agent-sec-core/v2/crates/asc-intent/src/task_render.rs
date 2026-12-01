//! Produces the Cedar representation shared by intent generation and export.

use std::str::FromStr as _;

use asc_policy_cedar::{CedarError, check_source_budget, schema};
use asc_policy_types::cedar::CedarPolicySource;
use cedar_policy::{PolicySet, PrincipalConstraint};
use cedar_policy_core::parser::{Loc, Node, cst, text_to_cst};
use cedar_policy_formatter::{Config, policies_str_to_pretty};

/// Renders a task policy with typed subjects, sequential IDs, and readable spacing.
///
/// The optional agent guard scopes every statement. Task text restores source comments
/// from the draft's `L<number>` rule IDs.
/// A suffix such as `L5.2` identifies a second rule from the same task line.
/// Labels without a valid task line retain the draft's existing comments.
///
/// # Errors
/// Rejects invalid v3 sources, unsupported subjects or a failed reconstruction.
pub fn render_task_policy(
    text: &str,
    agent_type: Option<&str>,
    task: Option<&str>,
) -> Result<String, CedarError> {
    check_source_budget(text)?;
    let policies = PolicySet::from_str(text).map_err(Box::new)?;
    if policies.templates().next().is_some() {
        return Err(task_error("task rules must be static statements"));
    }
    for policy in policies.policies() {
        match policy.principal_constraint() {
            PrincipalConstraint::Any => {}
            PrincipalConstraint::Is(ty) if ty.to_string() == "SecCore::Subject" => {}
            _ => {
                return Err(task_error(
                    "task policy uses a different principal constraint",
                ));
            }
        }
    }
    if policies.policies().next().is_none() {
        return Ok(text.to_owned());
    }
    let guard = agent_type.map(task_agent_guard).transpose()?;
    let syntax = text_to_cst::parse_policies(text)
        .map_err(|_| task_error("could not read the task policy source spans"))?;
    let nodes = syntax.as_inner().ok_or_else(missing_task_span)?;
    let mut edited = text.to_owned();
    let lines = task.map(|task| task.lines().collect::<Vec<_>>());
    // Work from the end of the source so each earlier Cedar byte span remains valid.
    for (index, node) in nodes.0.iter().enumerate().rev() {
        let span = node.loc().ok_or_else(missing_task_span)?;
        let Some(cst::Policy::Policy(policy)) = node.as_inner() else {
            return Err(missing_task_span());
        };
        if let Some(guard) = &guard {
            insert_task_agent_guard(&mut edited, policy, span.end(), guard)?;
        }
        let principal = policy
            .variables
            .iter()
            .filter_map(Node::as_inner)
            .find(|var| var.variable.as_inner() == Some(&cst::Ident::Principal))
            .ok_or_else(missing_task_span)?;
        if principal.entity_type.is_none() {
            let at = principal
                .variable
                .loc()
                .ok_or_else(missing_task_span)?
                .end();
            edited.insert_str(at, " is SecCore::Subject");
        }
        set_task_id(&mut edited, policy, span.start(), index + 1)?;
        if let Some(comment) = lines
            .as_ref()
            .and_then(|lines| task_line_comment(text, policy, lines))
        {
            let start = index
                .checked_sub(1)
                .and_then(|previous| nodes.0[previous].loc())
                .map_or(0, Loc::end);
            edited.replace_range(start..span.start(), &comment);
            check_source_budget(&edited)?;
        }
    }
    check_source_budget(&edited)?;
    let text = policies_str_to_pretty(
        &edited,
        &Config {
            indent_width: 4,
            ..Config::default()
        },
    )
    .map_err(|_| task_error("could not format the task policy"))?;
    let rewritten = CedarPolicySource {
        schema: schema::embedded_reference(),
        text: format_when_braces(text)?,
    };
    asc_policy_cedar::validate(&rewritten)?;
    Ok(rewritten.text)
}

fn insert_task_agent_guard(
    text: &mut String,
    policy: &cst::PolicyImpl,
    end: usize,
    guard: &str,
) -> Result<(), CedarError> {
    let first = policy.conds.first();
    if let Some(condition) = first.and_then(Node::as_inner)
        && condition.cond.as_inner() == Some(&cst::Ident::When)
    {
        let expr = condition
            .expr
            .as_ref()
            .and_then(Node::loc)
            .ok_or_else(missing_task_span)?;
        // Keep disjunctions and conditional expressions within the original predicate.
        text.insert(expr.end(), ')');
        text.insert_str(expr.start(), &format!("{guard} && ("));
    } else {
        let start = first.and_then(Node::loc).map_or(end - 1, Loc::start);
        text.insert_str(start, &format!("\nwhen {{ {guard} }}\n"));
    }
    Ok(())
}

fn format_when_braces(mut text: String) -> Result<String, CedarError> {
    let syntax = text_to_cst::parse_policies(&text)
        .map_err(|_| task_error("could not read the formatted task policy"))?;
    let nodes = syntax.as_inner().ok_or_else(missing_task_span)?;
    for node in &nodes.0 {
        let Some(cst::Policy::Policy(policy)) = node.as_inner() else {
            return Err(missing_task_span());
        };
        for start in policy.conds.iter().filter_map(Node::loc).map(Loc::start) {
            // Restrict the whitespace edit to clause boundaries, including when a literal is multiline.
            if text[start..].starts_with("when\n{") {
                text.replace_range(start + 4..start + 5, " ");
            }
        }
    }
    Ok(text)
}

fn task_line_comment(text: &str, policy: &cst::PolicyImpl, lines: &[&str]) -> Option<String> {
    let value = task_id_annotation(policy)?
        .as_inner()?
        .value
        .as_ref()?
        .loc()?;
    let label = text[value.start()..value.end()]
        .strip_prefix("\"L")?
        .strip_suffix('"')?;
    let (number, suffix) = label.split_once('.').unwrap_or((label, "1"));
    let number = number.parse::<usize>().ok()?;
    let suffix = suffix.parse::<usize>().ok()?;
    let line = lines.get(number.checked_sub(1)?)?;
    if suffix == 0 || line.trim().is_empty() {
        return None;
    }
    // A displayed source line must remain a single Cedar comment even with control characters.
    let mut safe_line = String::with_capacity(line.len());
    for ch in line.chars() {
        if (ch.is_control() && ch != '\t') || matches!(ch, '\u{2028}' | '\u{2029}') {
            safe_line.extend(ch.escape_default());
        } else {
            safe_line.push(ch);
        }
    }
    Some(format!("\n\n// Task line {number}: {safe_line}\n"))
}

fn task_id_annotation(policy: &cst::PolicyImpl) -> Option<&Node<Option<cst::Annotation>>> {
    policy.annotations.iter().find(|node| {
        node.as_inner().is_some_and(|annotation| {
            matches!(annotation.key.as_inner(), Some(cst::Ident::Ident(name)) if name == "id")
        })
    })
}

fn task_agent_guard(name: &str) -> Result<String, CedarError> {
    if name.trim().is_empty() || name.chars().any(char::is_control) {
        return Err(task_error(
            "agent type must be a nonempty name without control characters",
        ));
    }
    let name = serde_json::to_string(name)
        .map_err(|_| task_error("agent type could not be represented as a Cedar string"))?;
    Ok(format!(
        "principal has agentType && principal.agentType == {name}"
    ))
}

fn set_task_id(
    text: &mut String,
    policy: &cst::PolicyImpl,
    start: usize,
    index: usize,
) -> Result<(), CedarError> {
    if let Some(node) = task_id_annotation(policy) {
        let annotation = node.as_inner().ok_or_else(missing_task_span)?;
        if let Some(value) = &annotation.value {
            let span = value.loc().ok_or_else(missing_task_span)?;
            text.replace_range(span.start()..span.end(), &format!("\"{index}\""));
        } else {
            let span = node.loc().ok_or_else(missing_task_span)?;
            text.insert_str(span.end(), &format!("(\"{index}\")"));
        }
    } else {
        text.insert_str(start, &format!("@id(\"{index}\")\n"));
    }
    Ok(())
}

fn missing_task_span() -> CedarError {
    task_error("task policy source span is missing")
}

fn task_error(reason: &'static str) -> CedarError {
    CedarError::Unsupported {
        policy_id: "policy-set".into(),
        reason,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn task_agent_guard_shares_the_when_and_preserves_disjunction_precedence() {
        let policy = r#"
permit(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
when { resource.path == "/" || resource.path like "/*" };
forbid(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
unless { resource.path == "/work/report" };"#;
        let output = render_task_policy(policy, Some("cosh"), None).unwrap();
        assert_eq!(output.matches("\nwhen {").count(), 2, "{output}");
        let flat = output.split_whitespace().collect::<Vec<_>>().join(" ");
        assert!(
            flat.contains(r#"when { principal has agentType && principal.agentType == "cosh" && (resource.path == "/" || resource.path like "/*") };"#),
            "{output}"
        );
        assert!(
            flat.contains(r#"when { principal has agentType && principal.agentType == "cosh" } unless { resource.path == "/work/report" };"#),
            "{output}"
        );
    }

    #[test]
    fn task_line_comments_quote_the_input_and_keep_source_order() {
        let task = "Prepare a release.\r\n\r\n允许读取报告。\u{2028}One source line.";
        let grant = r#"permit(principal, action == SecCore::Action::"file.read", resource is SecCore::File) when { resource.path == "/work/report" };"#;
        let policy = format!(
            "// Paraphrase\n@id(\"L3.1\") {grant}\n// Another paraphrase\n@id(\"L3.2\") {grant}\n// Unmapped\n@id(\"L2\") {grant}\n@id(\"L9\") {grant}\n@id(\"R1\") {grant}"
        );
        let output = render_task_policy(&policy, Some("cosh"), Some(task)).unwrap();
        for id in [1, 2] {
            assert!(output.contains(&format!(
                "// Task line 3: 允许读取报告。\\u{{2028}}One source line.\n@id(\"{id}\")"
            )));
        }
        assert_eq!(output.matches("// Task line ").count(), 2);
        assert!(!output.contains("paraphrase") && !output.contains("Paraphrase"));
        assert!(output.contains("// Unmapped\n@id(\"3\")"));
        assert!(output.contains("@id(\"5\")"));
        assert_eq!(output.matches("principal.agentType == \"cosh\"").count(), 5);
    }
}
