pub(crate) mod broker;
pub(crate) mod classification;
pub(crate) mod command_risk;
mod command_risk_build;
mod command_risk_carried;
mod command_risk_compound;
mod command_risk_git;
mod command_risk_launcher;
mod command_risk_model;
pub(crate) mod command_risk_output;
mod command_risk_parser;
mod command_risk_parser_quotes;
mod command_risk_pipeline;
#[cfg(test)]
mod command_risk_tests;
mod command_risk_verdict;
pub mod display;
pub(crate) mod guarded_diagnostic;
pub(crate) mod readonly_compound;
#[cfg(test)]
mod readonly_compound_tests;
pub(crate) mod readonly_interceptor;
pub(crate) mod readonly_pipeline;
#[cfg(test)]
mod readonly_pipeline_tests;
pub(crate) mod readonly_rules;
mod temp_output;
#[cfg(test)]
mod test_support;

pub(crate) fn strip_ansi(input: &str) -> String {
    let mut out = String::new();
    let mut chars = input.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '\x1b' && chars.peek().is_some_and(|next| *next == '[') {
            chars.next();
            for next in chars.by_ref() {
                if next.is_ascii_alphabetic() {
                    break;
                }
            }
        } else {
            out.push(ch);
        }
    }
    out
}

/// Collapse repeated slashes and `.`/`..` segments so non-canonical
/// spellings such as `//etc/shadow` or `/etc/../etc/shadow` cannot bypass
/// the literal path checks below.
fn lexically_normalize(path: &str) -> String {
    let absolute = path.starts_with('/');
    let mut segments: Vec<&str> = Vec::new();
    for segment in path.split('/') {
        match segment {
            "" | "." => {}
            ".." => {
                if segments.last().is_some_and(|last| *last != "..") {
                    segments.pop();
                } else if !absolute {
                    segments.push("..");
                }
            }
            other => segments.push(other),
        }
    }
    let joined = segments.join("/");
    if absolute {
        format!("/{joined}")
    } else if joined.is_empty() {
        path.to_owned()
    } else {
        joined
    }
}

/// A target is sensitive when either its literal spelling or its lexically
/// normalized spelling matches. Checking both keeps literal matches that
/// normalization would drop (for example `.ssh/..`) while still catching
/// non-canonical spellings such as `//etc/shadow`.
pub(crate) fn is_sensitive_target(token: &str) -> bool {
    let trimmed = token.trim_matches(|ch| ch == '"' || ch == '\'');
    if is_sensitive_spelling(trimmed) {
        return true;
    }
    // A token such as `--file=/etc/shadow`, `-f/etc/shadow`, or the clustered
    // GNU spelling `-nf/etc/shadow` carries its path as an attached option
    // value. Check every peeled value segment (including nested options) so
    // the sensitive-target guard sees the same path as a separately-spaced
    // argument does.
    let mut pending: Vec<(&str, usize)> = vec![(trimmed, 0)];
    while let Some((current, depth)) = pending.pop() {
        if depth >= 4 {
            continue;
        }
        for value in attached_option_values(current) {
            let value = value.trim_matches(|ch| ch == '"' || ch == '\'');
            if value.is_empty() {
                continue;
            }
            if is_sensitive_spelling(value) {
                return true;
            }
            pending.push((value, depth + 1));
        }
    }
    false
}

fn is_sensitive_spelling(token: &str) -> bool {
    let lower = token.to_ascii_lowercase();
    let normalized = lexically_normalize(&lower);
    matches_sensitive_spelling(&lower)
        || (normalized != lower && matches_sensitive_spelling(&normalized))
}

/// Candidate values attached to an option token without whitespace.
///
/// Long options have a single split (`--file=/etc/shadow` -> `/etc/shadow`).
/// Short options may be clustered (`-nf/etc/shadow`): the value may begin after
/// any option character, so every valid suffix after the leading `-` and one
/// option byte is a candidate. Callers recurse through these candidates to
/// handle values that themselves look like options.
fn attached_option_values(token: &str) -> Vec<&str> {
    let mut values = Vec::new();
    if let Some(rest) = token.strip_prefix("--") {
        if let Some(eq) = rest.find('=') {
            let split = 2 + eq;
            if split + 1 < token.len() {
                values.push(&token[split + 1..]);
            }
        }
        return values;
    }
    if token.starts_with('-') && !token.starts_with("--") {
        for split in 2..token.len() {
            if token.is_char_boundary(split) {
                values.push(&token[split..]);
            }
        }
    }
    values
}

/// `/proc/<pid>/...` entries exposing a process's environment, command line,
/// memory, descriptors, or root filesystem, mirroring the platform audit
/// guard's `/proc/*/...` rules. That glob's `*` crosses `/`, so the walk
/// continues below the pid segment to cover `/proc/<pid>/task/<tid>/environ`.
/// Relative spellings such as `proc/self/environ` are matched too: the
/// working directory is unknown at assessment time, and the readonly path
/// rule already refuses relative `proc` spellings for the same reason.
fn is_sensitive_proc_path(lower: &str) -> bool {
    let mut segments = lower
        .trim_start_matches('/')
        .split('/')
        .skip_while(|segment| matches!(*segment, "." | ".."));
    if segments.next() != Some("proc") {
        return false;
    }
    segments.next();
    let mut opened_dir = false;
    for segment in segments {
        if opened_dir {
            return true;
        }
        match segment {
            "environ" | "cmdline" | "mem" => return true,
            "fd" | "root" => opened_dir = true,
            _ => {}
        }
    }
    false
}

/// Whether a path names a credential directory itself. A recursive reader
/// such as `rg` given that operand reaches every secret below it.
fn is_credential_dir(lower: &str) -> bool {
    let dir = lower.trim_end_matches('/');
    let name = dir.rsplit('/').next().unwrap_or(dir);
    matches!(name, ".ssh" | ".gnupg" | ".aws" | ".kube" | ".docker")
        || dir == ".config/gh"
        || dir.ends_with("/.config/gh")
}

fn matches_sensitive_spelling(lower: &str) -> bool {
    let basename = lower.rsplit('/').next().unwrap_or(lower);
    is_sensitive_proc_path(lower)
        || is_credential_dir(lower)
        || lower.starts_with("/etc/sudoers.d/")
        || basename == ".env"
        || basename.starts_with(".env.")
        || basename == "id_rsa"
        || basename == "id_ed25519"
        || basename.ends_with(".pem")
        || basename.ends_with(".key")
        || basename.ends_with(".p12")
        || lower.contains(".ssh/")
        || lower.contains(".aws/credentials")
        || lower.contains(".git-credentials")
        || lower.contains(".docker/config.json")
        || lower.contains(".config/gh/")
        || lower.contains(".gnupg/")
        || lower.contains(".config/gcloud")
        || lower.contains(".azure")
        || lower.contains(".kube/config")
        || lower.contains(".npmrc")
        || lower.contains(".pypirc")
        || lower.contains(".netrc")
        || lower == "/etc/shadow"
        || lower == "/etc/sudoers"
        || basename == ".zsh_history"
        || basename == ".bash_history"
        || basename == ".fish_history"
}

pub use broker::{apply_readonly_config, can_run_approved_bash_tool};
pub use classification::{
    canonical_tool_name, classify_command_interaction, is_readonly_builtin_tool_name,
    is_shell_tool_name, known_provider_tool, obvious_tty_command_reason, provider_tool_class,
    ApprovalRisk, CommandInteractionProfile, KnownProviderTool, OutputStability, ProviderToolClass,
    PtyRequirement,
};
pub use command_risk::{
    assess_shell_command, blocked_shell_binding_assessment, AssessmentConfidence, AssessmentPolicy,
    AssessmentSource, AssessmentSummary, AutoAllowEvidence, AutoExecutionPolicy,
    AutoExecutionRoute, CommandAssessment, CommandShape, ExecutionDecision, InteractionRequirement,
    OutputExposure, OutputStability as CommandRiskOutputStability, ReadonlyEvidence, RiskImpact,
    RiskReason, SideEffectClass,
};
pub use guarded_diagnostic::{
    run_guarded_diagnostic, validate_guarded_diagnostic, GuardedDiagnosticConfig,
    GuardedDiagnosticError, GuardedDiagnosticOutput, GuardedDiagnosticPlan,
};
pub use readonly_pipeline::{
    run_readonly_pipeline, validate_readonly_pipeline, ReadonlyPipelineConfig,
    ReadonlyPipelineError, ReadonlyPipelineOutput, ReadonlyPipelinePlan, ReadonlyPipelineStage,
};
