//! Local logout commit plus separately reported remote revoke.

use std::sync::Arc;

use super::client::OAuthClient;
use super::contract::OAuthError;
use super::manager::OAuthCredentialManager;
use super::store::{OAuthLocalState, OAuthStore};

/// Login removed by a local logout commit.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RemovedLogin {
    /// Removed generation.
    pub generation: u64,
    /// Application id of the removed login.
    pub client_id: String,
}

/// Local and remote logout results, reported separately.
#[derive(Clone, Debug, Default)]
pub struct LogoutReport {
    /// Login removed locally, if any.
    pub removed: Option<RemovedLogin>,
    /// Whether the remote revoke succeeded.
    pub remote_revoked: bool,
    /// Non-sensitive remote failure category.
    pub remote_error: Option<OAuthError>,
    /// A late logout whose observed login no longer matches commits nothing.
    pub superseded: bool,
}

/// Commits local invalidation first and skips remote revoke if the current
/// local login is already observed to use the same token.
pub async fn run_logout(
    client: Arc<OAuthClient>,
    store: Arc<OAuthStore>,
    manager: Option<Arc<OAuthCredentialManager>>,
    expected_generation: Option<u64>,
) -> Result<LogoutReport, OAuthError> {
    let observed_store = store.clone();
    let observed = tokio::task::spawn_blocking(move || observed_store.read_state())
        .await
        .map_err(|_| OAuthError::Unavailable)??;
    if expected_generation.is_some_and(|expected| {
        observed.active.as_ref().map(|login| login.generation) != Some(expected)
    }) {
        return Ok(superseded());
    }
    if let Some(manager) = &manager {
        manager.retire().await;
    }
    logout_observed(client, store, observed).await
}

/// Removes only the observed selection, even if logout was queued before a new login.
pub async fn logout_observed(
    client: Arc<OAuthClient>,
    store: Arc<OAuthStore>,
    observed: OAuthLocalState,
) -> Result<LogoutReport, OAuthError> {
    let store_read = store.clone();
    let login = observed.active.clone();
    let token = tokio::task::spawn_blocking(move || match &login {
        Some(login) => store_read.load_login_refresh(login),
        None => Ok(None),
    })
    .await
    .unwrap_or(Err(OAuthError::Unavailable));
    if token == Err(OAuthError::GenerationChanged) {
        return Ok(superseded());
    }
    let store_commit = store.clone();
    let removed =
        match tokio::task::spawn_blocking(move || store_commit.commit_logout_if_current(&observed))
            .await
            .map_err(|_| OAuthError::Unavailable)?
        {
            Ok(removed) => removed,
            Err(OAuthError::GenerationChanged) => return Ok(superseded()),
            Err(error) => return Err(error),
        };
    let mut report = LogoutReport {
        removed: removed.as_ref().map(|login| RemovedLogin {
            generation: login.generation,
            client_id: login.client_id.clone(),
        }),
        remote_error: token.as_ref().err().copied(),
        ..Default::default()
    };
    let (Some(login), Ok(Some(token))) = (&removed, token) else {
        return Ok(report);
    };
    let store_guard = store.clone();
    let current_token = tokio::task::spawn_blocking(move || -> Result<_, OAuthError> {
        let state = store_guard.read_state()?;
        match &state.active {
            Some(active) => store_guard.load_login_refresh(active),
            None => Ok(None),
        }
    })
    .await
    .unwrap_or(Err(OAuthError::Unavailable));
    let current_token = match current_token {
        Ok(token) => token,
        Err(error) => {
            report.remote_error = Some(error);
            return Ok(report);
        }
    };
    if !should_revoke(&token, current_token.as_deref()) {
        report.remote_error = Some(OAuthError::GenerationChanged);
        return Ok(report);
    }
    match client.revoke(&login.client_id, &token).await {
        Ok(()) => report.remote_revoked = true,
        Err(error) => report.remote_error = Some(error),
    }
    Ok(report)
}

fn superseded() -> LogoutReport {
    LogoutReport {
        superseded: true,
        ..Default::default()
    }
}

fn should_revoke(old_token: &str, current_token: Option<&str>) -> bool {
    current_token != Some(old_token)
}

#[cfg(test)]
library_tests! {
mod tests {
    use super::super::client::{TEST_IDENTITY_ENDPOINT, TEST_REVOKE_ENDPOINT};
    use super::super::store::{OAuthSecretBackend, OAuthStore};
    use super::super::test_support::{http_response, MemoryBackend, OAuthFixture};
    use super::*;
    use std::sync::Mutex as StdMutex;

    async fn logged_in(
        fixture: &OAuthFixture,
    ) -> (tempfile::TempDir, Arc<OAuthStore>, Arc<OAuthClient>) {
        let dir = tempfile::tempdir().unwrap();
        let store = Arc::new(OAuthStore::new(
            dir.path(),
            Arc::new(MemoryBackend::default()),
        ));
        let starting = store.read_state().unwrap();
        store
            .commit_login(&starting, "client-1", "refresh-canary", None)
            .unwrap();
        let client = TEST_IDENTITY_ENDPOINT.sync_scope(fixture.endpoint.clone(), || {
            TEST_REVOKE_ENDPOINT.sync_scope(format!("{}/v1/revoke", fixture.endpoint), || {
                Arc::new(OAuthClient::new("https://unused.invalid".into()))
            })
        });
        (dir, store, client)
    }

    #[tokio::test]
    async fn logout_commits_locally_and_revokes_remotely() {
        let fixture = OAuthFixture::start().await;
        let (_dir, store, client) = logged_in(&fixture).await;
        let report = run_logout(client, store.clone(), None, Some(1))
            .await
            .unwrap();
        assert_eq!(report.removed.as_ref().unwrap().generation, 1);
        assert!(report.remote_revoked);
        assert!(report.remote_error.is_none());
        let state = store.read_state().unwrap();
        assert!(!state.selected);
        assert!(state.active.is_none());
        assert!(store.load_refresh(1).unwrap().is_none());
        let requests = fixture.requests.lock().await;
        let revoke = requests
            .iter()
            .find(|request| request.contains("/v1/revoke"))
            .unwrap();
        assert!(revoke.contains("client_id=client-1"));
        assert!(revoke.contains("token=refresh-canary"));
    }

    #[tokio::test]
    async fn revoke_failure_keeps_the_local_logout() {
        let fixture = OAuthFixture::start().await;
        *fixture.revoke_response.lock().await = http_response("500 Internal Server Error", "");
        let (_dir, store, client) = logged_in(&fixture).await;
        let report = run_logout(client, store.clone(), None, Some(1))
            .await
            .unwrap();
        assert!(report.removed.is_some());
        assert!(!report.remote_revoked);
        assert_eq!(report.remote_error, Some(OAuthError::UnknownServer));
        assert!(store.read_state().unwrap().active.is_none());
    }

    #[tokio::test]
    async fn unreadable_secret_store_does_not_prevent_local_logout() {
        struct UnavailableBackend {
            inner: MemoryBackend,
            unavailable: std::sync::atomic::AtomicBool,
        }
        impl OAuthSecretBackend for UnavailableBackend {
            fn set(&self, slot: &str, token: &str) -> Result<(), OAuthError> {
                self.inner.set(slot, token)
            }
            fn get(&self, slot: &str) -> Result<Option<String>, OAuthError> {
                if self.unavailable.load(std::sync::atomic::Ordering::SeqCst) {
                    Err(OAuthError::SecretStoreUnavailable)
                } else {
                    self.inner.get(slot)
                }
            }
            fn delete(&self, slot: &str) -> Result<(), OAuthError> {
                if self.unavailable.load(std::sync::atomic::Ordering::SeqCst) {
                    Err(OAuthError::SecretStoreUnavailable)
                } else {
                    self.inner.delete(slot)
                }
            }
        }
        let fixture = OAuthFixture::start().await;
        let (_fixture_dir, _fixture_store, client) = logged_in(&fixture).await;
        let dir = tempfile::tempdir().unwrap();
        let backend = Arc::new(UnavailableBackend {
            inner: MemoryBackend::default(),
            unavailable: std::sync::atomic::AtomicBool::new(false),
        });
        let store = Arc::new(OAuthStore::new(dir.path(), backend.clone()));
        let (login, _) = store
            .commit_login(&store.read_state().unwrap(), "client-1", "refresh-canary", None)
            .unwrap();
        backend.unavailable.store(true, std::sync::atomic::Ordering::SeqCst);
        let report = run_logout(client, store.clone(), None, Some(1)).await.unwrap();
        assert_eq!(report.removed.as_ref().unwrap().generation, 1);
        assert_eq!(report.remote_error, Some(OAuthError::SecretStoreUnavailable));
        assert!(!report.remote_revoked);
        backend.unavailable.store(false, std::sync::atomic::Ordering::SeqCst);
        let state = store.read_state().unwrap();
        assert!(!state.selected && state.active.is_none());
        assert_eq!(store.load_login_refresh(&login), Err(OAuthError::GenerationChanged));
        assert!(fixture.requests.lock().await.is_empty());
    }

    #[tokio::test]
    async fn logout_without_login_is_a_noop() {
        let fixture = OAuthFixture::start().await;
        let dir = tempfile::tempdir().unwrap();
        let store = Arc::new(OAuthStore::new(
            dir.path(),
            Arc::new(MemoryBackend::default()),
        ));
        let client = TEST_IDENTITY_ENDPOINT.sync_scope(fixture.endpoint.clone(), || {
            TEST_REVOKE_ENDPOINT.sync_scope(format!("{}/v1/revoke", fixture.endpoint), || {
                Arc::new(OAuthClient::new("https://unused.invalid".into()))
            })
        });
        let report = run_logout(client, store, None, None).await.unwrap();
        assert!(report.removed.is_none());
        assert!(!report.remote_revoked);
        assert!(fixture.requests.lock().await.is_empty());
    }

    #[tokio::test]
    async fn late_logout_cannot_touch_the_winning_session() {
        let fixture = OAuthFixture::start().await;
        let (_dir, store, client) = logged_in(&fixture).await;
        let current = store.read_state().unwrap();
        store
            .commit_login(&current, "client-2", "refresh-2", None)
            .unwrap();
        let report = run_logout(client, store.clone(), None, Some(1))
            .await
            .unwrap();
        assert!(report.superseded);
        assert!(report.removed.is_none());
        let state = store.read_state().unwrap();
        assert_eq!(state.active.as_ref().unwrap().generation, 2);
        assert_eq!(store.load_refresh(2).unwrap().as_deref(), Some("refresh-2"));
        assert!(
            fixture.requests.lock().await.is_empty(),
            "no revoke for a superseded logout"
        );
    }

    #[tokio::test]
    async fn login_committed_during_logout_token_read_wins() {
        struct PausedRead {
            inner: MemoryBackend,
            entered: StdMutex<Option<tokio::sync::oneshot::Sender<()>>>,
            release: StdMutex<std::sync::mpsc::Receiver<()>>,
        }
        impl OAuthSecretBackend for PausedRead {
            fn set(&self, slot: &str, token: &str) -> Result<(), OAuthError> {
                self.inner.set(slot, token)
            }
            fn get(&self, slot: &str) -> Result<Option<String>, OAuthError> {
                let token = self.inner.get(slot)?;
                if let Some(entered) = self.entered.lock().unwrap().take() {
                    entered.send(()).unwrap();
                    self.release
                        .lock()
                        .unwrap()
                        .recv_timeout(std::time::Duration::from_secs(5))
                        .unwrap();
                }
                Ok(token)
            }
            fn delete(&self, slot: &str) -> Result<(), OAuthError> {
                self.inner.delete(slot)
            }
        }
        let fixture = OAuthFixture::start().await;
        let (_fixture_dir, _fixture_store, client) = logged_in(&fixture).await;
        let dir = tempfile::tempdir().unwrap();
        let (entered, reading) = tokio::sync::oneshot::channel();
        let (release, released) = std::sync::mpsc::channel();
        let store = Arc::new(OAuthStore::new(
            dir.path(),
            Arc::new(PausedRead {
                inner: MemoryBackend::default(),
                entered: StdMutex::new(Some(entered)),
                release: StdMutex::new(released),
            }),
        ));
        store
            .commit_login(
                &store.read_state().unwrap(),
                "old-app",
                "synthetic-old",
                None,
            )
            .unwrap();
        let logout = tokio::spawn(run_logout(client, store.clone(), None, Some(1)));
        tokio::time::timeout(std::time::Duration::from_secs(5), reading)
            .await
            .unwrap()
            .unwrap();
        store
            .commit_login(
                &store.read_state().unwrap(),
                "new-app",
                "synthetic-new",
                None,
            )
            .unwrap();
        let winner = store.read_state().unwrap();
        release.send(()).unwrap();
        let report = logout.await.unwrap().unwrap();
        assert!(report.superseded && report.removed.is_none());
        assert_eq!(store.read_state().unwrap(), winner);
        assert_eq!(
            store.load_refresh(2).unwrap().as_deref(),
            Some("synthetic-new")
        );
        assert!(fixture.requests.lock().await.is_empty());
    }

    #[tokio::test]
    async fn logout_of_the_current_session_revokes_even_a_reused_token() {
        let fixture = OAuthFixture::start().await;
        let (_dir, store, client) = logged_in(&fixture).await;
        let current = store.read_state().unwrap();
        store
            .commit_login(&current, "client-2", "refresh-canary", None)
            .unwrap();
        let report = run_logout(client, store.clone(), None, Some(2))
            .await
            .unwrap();
        assert!(report.removed.is_some());
        assert!(
            report.remote_revoked,
            "no winning session remains, so revoke is safe"
        );
        assert!(store.read_state().unwrap().active.is_none());
    }

    #[test]
    fn revoke_guard_protects_a_winning_session_token() {
        assert!(!should_revoke("token-a", Some("token-a")));
        assert!(should_revoke("token-a", None));
        assert!(should_revoke("token-a", Some("token-b")));
    }
}
}
