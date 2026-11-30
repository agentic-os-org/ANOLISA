//! Shared OAuth source resolution and release-environment endpoint binding.

use std::path::Path;
use std::sync::Arc;

use crate::config::CoreConfig;
use crate::provider::sysom::oauth::resolve_source;
use crate::provider::sysom::oauth::store::{KeyringOAuthBackend, OAuthSecretBackend, OAuthStore};
pub(crate) use crate::provider::sysom::oauth::SourceState;

#[cfg(test)]
tokio::task_local! { pub(crate) static TEST_BACKEND: Arc<dyn OAuthSecretBackend>; }

#[cfg(test)]
tokio::task_local! { pub(crate) static TEST_CONFIG_DIR: std::path::PathBuf; }

#[cfg(test)]
fn test_config_dir() -> Option<std::path::PathBuf> {
    TEST_CONFIG_DIR.try_with(Clone::clone).ok()
}

/// Secret backend for the current build profile (test-injectable).
pub(crate) fn backend() -> Arc<dyn OAuthSecretBackend> {
    #[cfg(test)]
    if let Ok(backend) = TEST_BACKEND.try_with(Clone::clone) {
        return backend;
    }
    Arc::new(KeyringOAuthBackend)
}

/// Effective OAuth source for the live configuration directory.
pub(crate) fn effective(config: &CoreConfig) -> SourceState {
    #[cfg(test)]
    if let Some(dir) = test_config_dir() {
        return effective_in(&dir, config.ai.active_provider.as_deref());
    }
    effective_in(
        &crate::config::config_dir(),
        config.ai.active_provider.as_deref(),
    )
}

/// Resolution with an explicit directory; unreadable state blocks source fallback.
pub(crate) fn effective_in(dir: &Path, active_provider: Option<&str>) -> SourceState {
    match resolve_source(dir, active_provider, backend()) {
        Ok(SourceState::Active {
            generation,
            client_id,
            slot,
        }) => match crate::provider::sysom::oauth::contract::expected_client_id() {
            Some(expected) if client_id != expected => SourceState::NeedsLogin,
            _ => SourceState::Active {
                generation,
                client_id,
                slot,
            },
        },
        Ok(state) => state,
        Err(error) => {
            tracing::warn!(
                code = error.code(),
                "oauth state unreadable; refusing credential fallback"
            );
            SourceState::Unavailable(error)
        }
    }
}

/// Release-environment Identity/Copilot base for this build profile.
pub(crate) fn sysom_base() -> String {
    format!(
        "https://{}",
        crate::provider::sysom::oauth::contract::bound_host()
    )
}

/// Login-state store rooted at the live configuration directory.
pub(crate) fn store() -> Arc<OAuthStore> {
    #[cfg(test)]
    if let Some(dir) = test_config_dir() {
        return Arc::new(OAuthStore::new(&dir, backend()));
    }
    Arc::new(OAuthStore::new(&crate::config::config_dir(), backend()))
}

/// Active login generation, if the OAuth source is effective.
pub(crate) fn current_generation(config: &CoreConfig) -> Option<u64> {
    match effective(config) {
        SourceState::Active { generation, .. } => Some(generation),
        _ => None,
    }
}

#[cfg(test)]
pub(crate) fn current_domain(
    config: &CoreConfig,
) -> Result<Option<String>, crate::provider::sysom::oauth::contract::OAuthError> {
    Ok(current_binding(config)?.map(|(_, domain)| domain))
}

pub(crate) fn current_binding(
    config: &CoreConfig,
) -> Result<Option<(u64, String)>, crate::provider::sysom::oauth::contract::OAuthError> {
    match effective(config) {
        SourceState::Unavailable(error) => Err(error),
        SourceState::Active {
            generation,
            client_id,
            slot,
        } => store()
            .history_domain(&client_id, &slot)
            .map(|domain| Some((generation, domain))),
        _ => Ok(None),
    }
}

pub(crate) fn history_admission(
    bound: Option<u64>,
    domain: Option<&str>,
    provider: &dyn crate::provider::ContentGenerator,
    config: &CoreConfig,
) -> Result<(Option<u64>, Option<String>), crate::provider::sysom::oauth::contract::OAuthError> {
    use crate::provider::sysom::oauth::contract::OAuthError;
    let (current, current_domain) = match current_binding(config)? {
        Some((generation, domain)) => (Some(generation), Some(domain)),
        None => (None, None),
    };
    if !resume_binding_allowed(
        provider.auth_generation(),
        provider.auth_domain(),
        current,
        current_domain.as_deref(),
    ) {
        return Err(OAuthError::GenerationChanged);
    }
    if (bound.is_some() || domain.is_some())
        && !resume_binding_allowed(bound, domain, current, current_domain.as_deref())
    {
        return Err(OAuthError::GenerationChanged);
    }
    Ok((current, current_domain))
}

pub(crate) fn resume_binding_allowed(
    record: Option<u64>,
    domain: Option<&str>,
    current: Option<u64>,
    current_domain: Option<&str>,
) -> bool {
    record == current && domain == current_domain && (record.is_some() == domain.is_some())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resume_requires_both_generation_and_local_domain() {
        assert!(resume_binding_allowed(None, None, None, None));
        assert!(resume_binding_allowed(
            Some(1),
            Some("domain-a"),
            Some(1),
            Some("domain-a")
        ));
        assert!(!resume_binding_allowed(
            Some(1),
            Some("domain-a"),
            Some(1),
            Some("domain-b")
        ));
        assert!(!resume_binding_allowed(
            Some(1),
            None,
            Some(1),
            Some("domain-a")
        ));
        assert!(!resume_binding_allowed(
            Some(1),
            Some("domain-a"),
            None,
            None
        ));
        assert!(!resume_binding_allowed(
            None,
            None,
            Some(1),
            Some("domain-a")
        ));
    }

    #[test]
    fn legacy_oauth_envelope_without_domain_is_not_rebound() {
        let mut envelope = crate::session::PersistedSession::new(
            crate::session::ProviderSessionId::new(),
            "workspace".into(),
            "auto".into(),
            Vec::new(),
        );
        envelope.auth_generation = Some(1);
        envelope.auth_domain = Some("domain-a".into());
        let mut encoded = serde_json::to_value(&envelope).unwrap();
        assert_eq!(encoded["schema_version"], 1);
        encoded.as_object_mut().unwrap().remove("auth_domain");
        let legacy: crate::session::PersistedSession = serde_json::from_value(encoded).unwrap();
        assert!(legacy.auth_domain.is_none());
        assert!(!resume_binding_allowed(
            legacy.auth_generation,
            legacy.auth_domain.as_deref(),
            Some(1),
            Some("domain-a")
        ));
        assert!(resume_binding_allowed(None, None, None, None));
    }
}
