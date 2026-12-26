//! Shared parsing and admission checks for the `SecCore` schema.

use std::borrow::Cow;

use asc_policy_types::Validate;
use asc_policy_types::authoring::PolicySource;
use asc_policy_types::cedar::CedarPolicySource;
use cedar_policy::pst::{
    Clause, Effect, EntityOrSlot, EntityType, Expr, Literal, Name, PrincipalConstraint,
    StaticPolicy, Var,
};
use cedar_policy::{PolicySet, ValidationMode, ValidationWarning};
use unicode_width::UnicodeWidthChar;

use crate::{CedarError, advice::Advice, http, schema::validator};

pub(super) fn parse_and_validate(
    source: &CedarPolicySource,
) -> Result<(PolicySet, Vec<ValidationWarning>), CedarError> {
    PolicySource::Cedar(source.clone()).validate()?;
    check_source_budget(&source.text)?;
    let validator = validator(&source.schema)?;
    let policies: PolicySet = source.text.parse().map_err(Box::new)?;
    let checked = validation_view(&policies)?;

    let validation = validator.validate(&checked, ValidationMode::Strict);
    // The SDK reports action applicability as a warning; admission rejects it.
    let rejected_warnings: Vec<_> = validation
        .validation_warnings()
        .filter(|warning| matches!(warning, ValidationWarning::InvalidActionApplication(_)))
        .cloned()
        .collect();
    if !validation.validation_passed() || !rejected_warnings.is_empty() {
        return Err(CedarError::Validation {
            errors: validation.validation_errors().cloned().collect(),
            warnings: rejected_warnings,
        });
    }

    Ok((
        policies,
        validation.validation_warnings().cloned().collect(),
    ))
}

/// Bounds source size, token count, and recursive forms before parsing Cedar.
///
/// # Errors
/// Rejects source exceeding any of the shared frontend limits.
pub fn check_source_budget(text: &str) -> Result<(), CedarError> {
    let reject = || {
        unsupported(
            "policy-set",
            "source exceeds 256 KiB, 64 nesting levels, prefix operators or conditionals, or 512 tokens per statement",
        )
    };
    if text.len() > 256 * 1024 {
        return Err(reject());
    }
    let bytes = text.as_bytes();
    let (mut index, mut depth, mut prefix, mut conditionals, mut tokens) = (0, 0_usize, 0, 0, 0);
    while index < bytes.len() {
        let byte = bytes[index];
        if byte.is_ascii_whitespace() {
            index += 1;
            continue;
        }
        if byte == b'/' && bytes.get(index + 1) == Some(&b'/') {
            index += 2;
            while index < bytes.len() && bytes[index] != b'\n' {
                index += 1;
            }
            continue;
        }
        if byte == b'/' && bytes.get(index + 1) == Some(&b'*') {
            index += 2;
            while index < bytes.len()
                && !(bytes[index] == b'*' && bytes.get(index + 1) == Some(&b'/'))
            {
                index += 1;
            }
            index = (index + 2).min(bytes.len());
            continue;
        }
        tokens += 1;
        if byte == b'"' {
            prefix = 0;
            index += 1;
            while index < bytes.len() {
                match bytes[index] {
                    b'\\' => index = (index + 2).min(bytes.len()),
                    b'"' => {
                        index += 1;
                        break;
                    }
                    _ => index += 1,
                }
            }
        } else if byte.is_ascii_alphanumeric() || byte == b'_' {
            prefix = 0;
            let start = index;
            index += 1;
            while index < bytes.len()
                && (bytes[index].is_ascii_alphanumeric() || bytes[index] == b'_')
            {
                index += 1;
            }
            if &bytes[start..index] == b"if" {
                conditionals += 1;
            }
        } else {
            match byte {
                b'(' | b'[' | b'{' => depth += 1,
                b')' | b']' | b'}' => {
                    depth = depth.saturating_sub(1);
                    prefix = 0;
                }
                b';' => {
                    tokens = 0;
                    prefix = 0;
                    conditionals = 0;
                }
                b'!' | b'-' => prefix += 1,
                _ => {}
            }
            index += 1;
        }
        if depth > 64 || prefix > 64 || conditionals > 64 || tokens > 512 {
            return Err(reject());
        }
    }
    Ok(())
}

fn validation_view(policies: &PolicySet) -> Result<Cow<'_, PolicySet>, CedarError> {
    if let Some(template) = policies.templates().next() {
        return Err(unsupported(
            template.id().as_ref(),
            "template linking is not supported",
        ));
    }
    if policies.policies().next().is_none() {
        return Err(unsupported(
            "policy-set",
            "at least one static policy is required",
        ));
    }
    let mut syntax = policies.to_pst().map_err(Box::new)?;
    let mut narrowed = false;
    for (id, statement) in &mut syntax.policies {
        if crate::deployment::is_cgroup(statement) {
            crate::deployment::split_subject(statement)?;
        } else {
            if uses_cgroup_selector(statement) {
                return Err(unsupported(
                    &id.to_string(),
                    "cgroup selectors require principal is SecCore::Cgroup",
                ));
            }
            if statement.body().principal == PrincipalConstraint::Any
                && !crate::deployment::bare_principal(statement)
            {
                // Only an explicit Cgroup header opts in. Preserve the Subject type for
                // unqualified principal expressions, without changing deployment or PDP input.
                let mut body = statement.body().clone();
                let name = Name::qualified(["SecCore"], "Subject")
                    .map_err(|error| CedarError::Representation(Box::new(error.into())))?;
                body.principal = PrincipalConstraint::Is(EntityType::from_name(name));
                *statement = StaticPolicy::try_from(body)
                    .map_err(|_| unsupported(&id.to_string(), "invalid static policy"))?;
                narrowed = true;
            }
        }
        // Cedar can accept a guard on an absent attribute as an always-false condition.
        if statement.body().clauses().iter().any(|clause| {
            let (Clause::When(expr) | Clause::Unless(expr)) = clause;
            expr.reduce(
                &|expr| match expr {
                    Expr::GetAttr { attr, .. } => (attr == "agent_type").then_some(true),
                    Expr::HasAttr { attrs, .. } => attrs
                        .iter()
                        .any(|attr| attr == "agent_type")
                        .then_some(true),
                    _ => None,
                },
                &|a, b| a || b,
                false,
            )
        }) {
            return Err(CedarError::LegacyAgentType {
                statement_id: id.to_string(),
            });
        }
        let body = statement.body();
        for (name, value) in &body.annotations {
            match name.as_str() {
                "id" if !value.is_empty() => {}
                name if http::is_annotation(name) => {}
                "message" => {
                    if body.effect != Effect::Forbid
                        || value.len() > 512
                        || !is_displayable_annotation(value)
                    {
                        return Err(unsupported(
                            &id.to_string(),
                            "message requires a forbid and a nonblank single line of at most \
                             512 UTF-8 bytes without control characters or bidi controls",
                        ));
                    }
                }
                "advice" if body.effect == Effect::Permit => {
                    Advice::parse(value).map_err(|_| {
                        unsupported(
                            &id.to_string(),
                            "advice must follow the supported execution contract",
                        )
                    })?;
                }
                _ => {
                    return Err(unsupported(
                        &id.to_string(),
                        "unsupported annotation or advice on forbid",
                    ));
                }
            }
        }
    }
    if narrowed {
        Ok(Cow::Owned(PolicySet::from_pst(syntax).map_err(Box::new)?))
    } else {
        Ok(Cow::Borrowed(policies))
    }
}

// A cgroup must be discoverable through its exact deployment header. An entity ID,
// an "is" in a clause or an attribute guard alone cannot establish that binding.
fn uses_cgroup_selector(statement: &StaticPolicy) -> bool {
    let body = statement.body();
    let attribute = |base: &Expr, attr: &str| {
        (matches!(base, Expr::Var(Var::Principal))
            && matches!(attr, "cgroupId" | "kubernetes" | "sessionId"))
        .then_some(true)
    };
    match &body.principal {
        PrincipalConstraint::Eq(EntityOrSlot::Entity(uid))
        | PrincipalConstraint::In(EntityOrSlot::Entity(uid))
        | PrincipalConstraint::IsIn(_, EntityOrSlot::Entity(uid))
            if uid.ty.to_string() == "SecCore::Cgroup" =>
        {
            return true;
        }
        _ => {}
    }
    body.clauses().iter().any(|clause| {
        let (Clause::When(expr) | Clause::Unless(expr)) = clause;
        expr.reduce(
            &|expr| match expr {
                Expr::GetAttr { expr, attr } => attribute(expr, attr),
                Expr::HasAttr { expr, attrs } => attribute(expr, &attrs.head),
                Expr::Is { entity_type, .. } => {
                    (entity_type.to_string() == "SecCore::Cgroup").then_some(true)
                }
                Expr::Literal(Literal::EntityUID(id)) => {
                    (id.ty.to_string() == "SecCore::Cgroup").then_some(true)
                }
                _ => None,
            },
            &|a, b| a || b,
            false,
        )
    })
}

/// Checks that a single-line annotation has non-whitespace content of positive
/// display width and contains no control characters or bidirectional controls.
/// Callers enforce the byte budget for each annotation separately.
pub fn is_displayable_annotation(value: &str) -> bool {
    // Joiners can be part of a word or emoji but cannot stand alone as an explanation.
    !value.chars().any(is_display_control)
        && value
            .chars()
            .any(|ch| !ch.is_whitespace() && ch.width().is_some_and(|width| width > 0))
}

fn is_display_control(ch: char) -> bool {
    ch.is_control()
        || matches!(ch, '\u{061c}' | '\u{200e}'..='\u{200f}' | '\u{2028}'..='\u{202e}' | '\u{2066}'..='\u{2069}')
}

fn unsupported(policy_id: &str, reason: &'static str) -> CedarError {
    CedarError::Unsupported {
        policy_id: policy_id.to_owned(),
        reason,
    }
}
