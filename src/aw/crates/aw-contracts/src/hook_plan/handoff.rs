//! Ordering of logical rewrites and verified post-permission adoption.

/// Identifies the step that needs post-permission adoption, if one is configured.
///
/// A first logical rewrite may also observe. A step that can deny and replace,
/// or a rewrite following other checks, requires a terminal handoff.
///
/// # Errors
/// Rejects multiple rewrites, invalid positions and fail-open enforcing steps.
pub fn input_handoff<'a, E>(
    steps: impl Iterator<Item = (&'a str, E, bool)>,
) -> Result<Option<&'a str>, &'static str>
where
    E: Iterator<Item = &'a str> + Clone,
{
    let mut seen_rewrite = false;
    let mut handoff = None;
    let mut closed = true;
    for (index, (id, mut effects, block)) in steps.enumerate() {
        closed &= block;
        if handoff.is_some() {
            return Err(INPUT_REPLACEMENT_ORDER);
        }
        if effects.clone().any(|effect| effect == "replace_input") {
            if seen_rewrite
                || !effects
                    .clone()
                    .all(|effect| matches!(effect, "observe" | "block" | "replace_input"))
            {
                return Err(INPUT_REPLACEMENT_ORDER);
            }
            seen_rewrite = true;
            if index > 0 || effects.any(|effect| effect == "block") {
                handoff = Some(id);
            }
        }
    }
    if seen_rewrite && !closed {
        return Err(INPUT_REPLACEMENT_ORDER);
    }
    Ok(handoff)
}

const INPUT_REPLACEMENT_ORDER: &str =
    "input replacement requires one initial logical rewrite or terminal handoff and fail-closed before steps";

/// Admission diagnostic when an entrypoint cannot adopt arguments after native checks.
pub const HANDOFF_UNSUPPORTED: &str = "entrypoint lacks post-permission input handoff";
