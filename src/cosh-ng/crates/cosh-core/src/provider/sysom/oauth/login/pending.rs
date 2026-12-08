use std::sync::Arc;

use tokio::sync::watch;
use tokio::time::Instant;

use super::super::contract::{FirstGrant, OAuthError};
use super::super::store::{
    CommitPlan, ConfirmedGrant, OAuthLocalState, OAuthStore, ProviderConfigVersion,
};
use super::LoginOutcome;

pub(super) struct PendingLogin {
    store: Arc<OAuthStore>,
    starting: (OAuthLocalState, ProviderConfigVersion),
    client_id: String,
    grant: FirstGrant,
    provider_snapshot: Option<String>,
    deadline: Instant,
}

impl std::fmt::Debug for PendingLogin {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("PendingLogin")
            .finish_non_exhaustive()
    }
}

impl PendingLogin {
    pub(super) fn new(
        store: Arc<OAuthStore>,
        starting: (OAuthLocalState, ProviderConfigVersion),
        client_id: String,
        grant: FirstGrant,
        provider_snapshot: Option<String>,
        deadline: Instant,
    ) -> Self {
        Self {
            store,
            starting,
            client_id,
            grant,
            provider_snapshot,
            deadline,
        }
    }

    #[cfg(test)]
    pub(super) async fn finish(
        self,
        cancel: watch::Receiver<bool>,
    ) -> Result<LoginOutcome, OAuthError> {
        self.finish_observed(cancel, |_| Ok(())).await
    }

    pub(super) async fn finish_observed(
        self,
        cancel: watch::Receiver<bool>,
        observe: impl FnOnce(&CommitPlan) -> Result<(), OAuthError> + Send + 'static,
    ) -> Result<LoginOutcome, OAuthError> {
        if *cancel.borrow() || cancel.has_changed().is_err() {
            return Err(OAuthError::Cancelled);
        }
        if Instant::now() >= self.deadline {
            return Err(OAuthError::Timeout);
        }
        let deadline = self.deadline;
        self.commit(cancel, deadline, observe).await
    }

    async fn commit(
        self,
        cancel: watch::Receiver<bool>,
        deadline: Instant,
        observe: impl FnOnce(&CommitPlan) -> Result<(), OAuthError> + Send + 'static,
    ) -> Result<LoginOutcome, OAuthError> {
        tokio::task::spawn_blocking(move || {
            let (login, _) = self.store.commit_login_observed(
                &self.starting.0,
                (
                    &self.client_id,
                    Some(ConfirmedGrant {
                        account_id: &self.grant.account_id,
                        config_version: self.starting.1,
                    }),
                ),
                &self.grant.refresh_token,
                self.provider_snapshot,
                Some(&cancel),
                Some(deadline),
                observe,
            )?;
            let domain = self
                .store
                .history_domain(&login.client_id, &login.slot)
                .ok();
            Ok(LoginOutcome {
                generation: login.generation,
                client_id: login.client_id,
                domain,
            })
        })
        .await
        .map_err(|_| OAuthError::Unavailable)?
    }
}
