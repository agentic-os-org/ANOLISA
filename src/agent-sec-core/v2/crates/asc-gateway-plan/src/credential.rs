//! Match server-persisted credential bindings to canonical Cedar rule identities.

use std::collections::BTreeMap;

use asc_credential_store::CredentialId;
use asc_policy_cedar::http::CredentialRule;
use asc_policy_types::policy::CredentialBinding;

use crate::PlanError;

pub(super) fn resolve_bindings<'a>(
    credential_bindings: &'a [CredentialBinding],
    rules: &[CredentialRule],
    selected_only: bool,
) -> Result<BTreeMap<&'a str, (usize, CredentialId)>, PlanError> {
    let invalid = || PlanError::Invalid {
        field: "credentialBindings",
        reason: "must bind every Cedar rule identity exactly once to a valid persisted pair ID",
    };
    if !selected_only && credential_bindings.len() != rules.len() {
        return Err(invalid());
    }
    let mut bindings = BTreeMap::new();
    // RuleSource names the position in the full pinned revision, across all selections.
    let mut canonical: Vec<_> = credential_bindings.iter().collect();
    canonical.sort_unstable_by(|a, b| a.rule_id.cmp(&b.rule_id));
    for (rule_index, binding) in canonical
        .into_iter()
        .enumerate()
        .filter(|(_, binding)| rules.iter().any(|rule| rule.rule_id == binding.rule_id))
    {
        let pair_id = CredentialId::new(binding.pair_id.clone()).map_err(|_| invalid())?;
        if bindings
            .insert(binding.rule_id.as_str(), (rule_index, pair_id))
            .is_some()
        {
            return Err(invalid());
        }
    }
    if bindings.len() != rules.len() {
        return Err(invalid());
    }
    Ok(bindings)
}
