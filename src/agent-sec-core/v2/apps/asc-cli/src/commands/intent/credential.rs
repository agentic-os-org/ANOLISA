//! Attaches one administrator-reviewed Gateway rule locally to a task candidate.

use std::path::Path;

use asc_intent::render_task_policy;
use asc_policy_cedar::{deployment, http, schema};
use asc_policy_types::cedar::CedarPolicySource;

use super::IntentFailure;

/// A validated local rule whose selector agrees with the task's agent category.
pub(super) struct CredentialPolicy(String);

impl CredentialPolicy {
    pub(super) fn read(path: &Path, agent_type: &str) -> Result<Self, IntentFailure> {
        if !rustix::process::geteuid().is_root() {
            return Err(IntentFailure::Credential(
                "credential policy export requires root",
            ));
        }
        let data = asc_credential_store::read_root_asset(path, 16 * 1024).map_err(|_| {
            IntentFailure::Credential("cannot read a trusted credential policy file")
        })?;
        let text = String::from_utf8(data)
            .map_err(|_| IntentFailure::Credential("credential policy must be UTF-8 Cedar"))?;
        Self::validate(text, agent_type)
    }

    fn validate(text: String, agent_type: &str) -> Result<Self, IntentFailure> {
        let invalid = || {
            IntentFailure::Credential(
                "credential policy must contain one Gateway rule with an exact HTTPS method, host and path, the selected agent type, and a non-root owner UID",
            )
        };
        let source = CedarPolicySource {
            schema: schema::embedded_reference(),
            text,
        };
        let statements = deployment::statements(&source).map_err(|_| invalid())?;
        let [statement] = statements.as_slice() else {
            return Err(invalid());
        };
        let Some(deployment::SubjectSelector::Process {
            agent_type: selected,
            owner_uid,
        }) = statement.subject.as_ref().ok().and_then(Option::as_ref)
        else {
            return Err(invalid());
        };
        let rules = http::compile(&source).map_err(|_| invalid())?;
        let [rule] = rules.as_slice() else {
            return Err(invalid());
        };
        if selected != agent_type
            || owner_uid.is_none_or(|uid| uid == 0)
            || rule.methods.len() != 1
            || rule.path.as_ref().is_none_or(|path| path.kind != "eq")
        {
            return Err(invalid());
        }
        Ok(Self(source.text))
    }

    pub(super) fn attach(&self, task_policy: &str) -> Result<String, IntentFailure> {
        render_task_policy(
            &format!(
                "{task_policy}\n\n// Gateway credential rule selected by the administrator.\n{}",
                self.0
            ),
            None,
            None,
        )
        .map_err(|_| IntentFailure::Credential("could not validate the combined Cedar policy"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const PROFILE: &str = include_str!("../../../tests/fixtures/intent-credential.cedar");

    #[test]
    fn supplied_rule_requires_a_matching_identity_and_an_exact_http_target() {
        for invalid in [
            "not a policy".to_owned(),
            format!("{PROFILE}\npermit(principal, action, resource);"),
            PROFILE.replace(" && principal.ownerUid == 1000", ""),
            PROFILE.replace("ownerUid == 1000", "ownerUid == 0"),
            PROFILE.replace(
                "context.input.path == \"/user\"",
                "context.input.path like \"/*\"",
            ),
            PROFILE.replace(" && context.input.path == \"/user\"", ""),
            PROFILE.replace("context.input.method == \"GET\" && ", ""),
            PROFILE.replace("@modify(\"inject_credential\")", "@modify(\"unsupported\")"),
        ] {
            assert!(CredentialPolicy::validate(invalid, "cosh").is_err());
        }
        assert!(CredentialPolicy::validate(PROFILE.into(), "other").is_err());
        let policy = CredentialPolicy::validate(PROFILE.into(), "cosh").unwrap();
        assert!(policy.attach("/* invalid input").is_err());
        let combined = policy.attach(r#"permit(principal is SecCore::Subject, action == SecCore::Action::"process.spawn", resource is SecCore::Process)
when { resource.program == "/bin/bash" };"#).unwrap();
        let source = CedarPolicySource {
            schema: schema::embedded_reference(),
            text: combined,
        };
        let rules = http::compile(&source).unwrap();
        assert_eq!(rules[0].rule_id, "2");
        assert!(asc_policy_cedar::request_authorization_eligible(&source).unwrap());
    }
}
