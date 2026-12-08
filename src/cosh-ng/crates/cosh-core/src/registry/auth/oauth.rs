//! Registry OAuth logout and provider-switch supersede.
//!
use std::sync::Arc;

use serde_json::{json, Value};

use super::super::OutputMessage;
use crate::config::CoreConfig;
use crate::provider::sysom::oauth::client::OAuthClient;
use crate::provider::sysom::oauth::contract::OAuthError;
use crate::provider::sysom::oauth::logout::logout_observed;
use crate::provider::sysom::oauth::store::{OAuthLocalState, OAuthStore};

fn response(request_id: &str, data: Value) -> OutputMessage {
    OutputMessage::RegistryResponse {
        request_id: request_id.to_string(),
        success: true,
        data: Some(data),
        error: None,
    }
}

pub(super) async fn logout(request_id: &str, _config: &CoreConfig) -> OutputMessage {
    let client = Arc::new(OAuthClient::new(crate::auth::oauth::sysom_base()));
    let store = crate::auth::oauth::store();
    let result = match store.read_state() {
        Ok(state) => logout_observed(client, store, state).await,
        Err(error) => Err(error),
    };
    match result {
        Ok(report) => response(
            request_id,
            json!({
                "removed_generation": report.removed.as_ref().map(|removed| removed.generation),
                "remote_revoked": report.remote_revoked,
                "remote_error_code": report.remote_error.map(|error| error.code()),
                "superseded": report.superseded,
            }),
        ),
        Err(error) => OutputMessage::RegistryResponse {
            request_id: request_id.to_string(),
            success: false,
            data: Some(json!({"error_code": error.code()})),
            error: Some(error.code().to_string()),
        },
    }
}

pub(super) fn observe_for_provider_select() -> Option<(Arc<OAuthStore>, OAuthLocalState)> {
    let store = crate::auth::oauth::store();
    let state = store.read_state().ok()?;
    (state.selected || state.active.is_some()).then_some((store, state))
}

pub(super) async fn retire_after_provider_select(
    previous: Option<(Arc<OAuthStore>, OAuthLocalState)>,
) {
    let Some((store, state)) = previous else {
        return;
    };
    match tokio::task::spawn_blocking(move || store.commit_logout_if_current(&state)).await {
        Ok(Ok(_) | Err(OAuthError::GenerationChanged)) => {}
        Ok(Err(error)) => tracing::warn!(
            code = error.code(),
            "could not retire previous OAuth selection"
        ),
        Err(_) => tracing::warn!("could not retire previous OAuth selection"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::provider::sysom::oauth::store::OAuthSecretBackend;

    struct MemoryBackend;

    impl OAuthSecretBackend for MemoryBackend {
        fn set(&self, _: &str, _: &str) -> Result<(), OAuthError> {
            Ok(())
        }
        fn get(&self, _: &str) -> Result<Option<String>, OAuthError> {
            panic!("provider selection must not read refresh credentials")
        }
        fn delete(&self, _: &str) -> Result<(), OAuthError> {
            Ok(())
        }
    }

    #[tokio::test]
    async fn explicit_selection_supersedes_only_the_pre_write_login() {
        for (had_login, expires) in [(false, false), (true, false), (true, true)] {
            let directory = tempfile::tempdir().unwrap();
            crate::auth::oauth::TEST_CONFIG_DIR
                .scope(
                    directory.path().to_owned(),
                    crate::auth::oauth::TEST_BACKEND.scope(Arc::new(MemoryBackend), async {
                        let store = crate::auth::oauth::store();
                        if had_login {
                            let (login, _) = store
                                .commit_login(
                                    &store.read_state().unwrap(),
                                    "old-app",
                                    "unused",
                                    None,
                                )
                                .unwrap();
                            if expires {
                                store.deactivate_login(&login).unwrap();
                            }
                        }
                        let previous = observe_for_provider_select();
                        assert_eq!(previous.is_some(), had_login);
                        let (winner, _) = store
                            .commit_login(
                                &store.read_state().unwrap(),
                                "new-app",
                                "unused",
                                Some("new-provider".into()),
                            )
                            .unwrap();
                        retire_after_provider_select(previous).await;
                        assert_eq!(store.read_state().unwrap().active, Some(winner));
                    }),
                )
                .await;
        }
    }
}
