//! Managed browser login task shared by /auth and Guide.

use std::sync::Arc;
use std::time::Duration;
use tokio::sync::watch;
use tokio::time::Instant;

use super::client::OAuthClient;
use super::contract::{self, OAuthError, CALLBACK_PORT, EXCHANGE_DEADLINE};
use super::loopback::{CallbackListener, READ_TIMEOUT};
use super::store::OAuthStore;

mod handoff;
mod pending;

#[cfg(test)]
#[allow(dead_code)]
pub(crate) fn run_fixture_handoff(
    program: &str,
    payload: &[u8],
    failure: OAuthError,
    deadline: std::time::Instant,
    cancel: Option<watch::Receiver<bool>>,
) -> Result<(), OAuthError> {
    let _ = failure;
    let url = std::str::from_utf8(payload).map_err(|_| OAuthError::InvalidParameter)?;
    handoff::run_handoff_with_cancel(program, url, deadline, cancel)
}

/// Shorter than the five-minute challenge validity so exchange keeps budget.
pub const LOGIN_DEADLINE: Duration = Duration::from_secs(240);
const BROWSER_HANDOFF_LIMIT: Duration = Duration::from_secs(10);
const TOTAL_LOGIN_LIMIT: Duration = Duration::from_secs(360);
const CHALLENGE_PROOF_LIFETIME: Duration = Duration::from_secs(300);

/// System browser handoff; temporary authorization URLs may enter opener argv.
pub trait BrowserOpener: Send + Sync {
    /// Opens the verified authorization URL in the default browser.
    fn open(&self, url: &str) -> Result<(), OAuthError>;
    fn commit_planned(&self, _plan: &super::store::CommitPlan) -> Result<(), OAuthError> {
        Ok(())
    }
    /// Cancels browser handoff when its owning login is cancelled.
    fn open_with_cancel(
        &self,
        url: &str,
        cancel: watch::Receiver<bool>,
        deadline: Instant,
    ) -> Result<(), OAuthError> {
        if *cancel.borrow() {
            return Err(OAuthError::Cancelled);
        }
        if Instant::now() >= deadline {
            return Err(OAuthError::CallbackTimeout);
        }
        self.open(url)
    }
}

/// Uses the platform's standard default-browser command.
pub struct SystemBrowserOpener;

impl BrowserOpener for SystemBrowserOpener {
    fn open(&self, url: &str) -> Result<(), OAuthError> {
        self.open_with_cancel(
            url,
            watch::channel(false).1,
            Instant::now() + BROWSER_HANDOFF_LIMIT,
        )
    }

    fn open_with_cancel(
        &self,
        url: &str,
        cancel: watch::Receiver<bool>,
        deadline: Instant,
    ) -> Result<(), OAuthError> {
        let program = handoff::browser_program().ok_or(OAuthError::BrowserUnavailable)?;
        handoff::run_handoff_with_cancel(program, url, handoff_deadline(deadline), Some(cancel))
    }
}

fn remaining_browser_budget(deadline: Instant) -> Result<Duration, OAuthError> {
    let remaining = deadline.saturating_duration_since(Instant::now());
    if remaining.is_zero() {
        return Err(OAuthError::CallbackTimeout);
    }
    Ok(remaining)
}

fn handoff_deadline(deadline: Instant) -> std::time::Instant {
    deadline
        .min(Instant::now() + BROWSER_HANDOFF_LIMIT)
        .into_std()
}

async fn open_authorization_link(
    opener: Arc<dyn BrowserOpener>,
    url: Arc<str>,
    mut cancel: watch::Receiver<bool>,
    deadline: Instant,
) -> Result<(), OAuthError> {
    if *cancel.borrow() || cancel.has_changed().is_err() {
        return Err(OAuthError::Cancelled);
    }
    let _child_signal = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::child())
        .map_err(|_| OAuthError::BrowserUnavailable)?;
    let (owner, handoff_cancel) = watch::channel(false);
    let cancellation = HandoffCancellation(owner);
    let mut handoff = tokio::task::spawn_blocking(move || {
        opener.open_with_cancel(&url, handoff_cancel, deadline)
    });
    tokio::select! {
        biased;
        _ = cancel.changed() => {
            cancellation.stop();
            let _ = handoff.await;
            Err(OAuthError::Cancelled)
        }
        result = &mut handoff => result.map_err(|_| OAuthError::BrowserUnavailable)?,
    }
}

struct HandoffCancellation(watch::Sender<bool>);

impl HandoffCancellation {
    fn stop(&self) {
        let _ = self.0.send(true);
    }
}

impl Drop for HandoffCancellation {
    fn drop(&mut self) {
        self.stop();
    }
}

/// Safe result: local login binding and application id, never credentials.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LoginOutcome {
    /// Committed login generation.
    pub generation: u64,
    /// Verified Native application id.
    pub client_id: String,
    /// Local history domain of the committed login, if observed.
    pub domain: Option<String>,
}

/// Budgets and snapshot for one managed login attempt.
pub struct LoginParams {
    /// Callback port (fixed in production, ephemeral in tests).
    pub port: u16,
    /// Shared challenge, handoff and callback budget.
    pub login_deadline: Duration,
    /// Exchange request budget with network margin.
    pub exchange_deadline: Duration,
    /// `[ai].active_provider` snapshot for supersede detection.
    pub provider_snapshot: Option<String>,
}

impl Default for LoginParams {
    fn default() -> Self {
        Self {
            port: CALLBACK_PORT,
            login_deadline: LOGIN_DEADLINE,
            exchange_deadline: EXCHANGE_DEADLINE,
            provider_snapshot: None,
        }
    }
}

/// Exchanges a browser-authorized grant and commits it within the original deadline.
pub async fn run_login(
    client: Arc<OAuthClient>,
    store: Arc<OAuthStore>,
    opener: Arc<dyn BrowserOpener>,
    params: LoginParams,
    cancel: watch::Receiver<bool>,
) -> Result<LoginOutcome, OAuthError> {
    let commit_observer = opener.clone();
    let pending = prepare_login(client, store, opener, params, cancel.clone()).await?;
    pending
        .finish_observed(cancel, move |plan| commit_observer.commit_planned(plan))
        .await
}

async fn prepare_login(
    client: Arc<OAuthClient>,
    store: Arc<OAuthStore>,
    opener: Arc<dyn BrowserOpener>,
    params: LoginParams,
    mut cancel: watch::Receiver<bool>,
) -> Result<pending::PendingLogin, OAuthError> {
    if !client.can_start_login() {
        return Err(OAuthError::Unavailable);
    }
    if *cancel.borrow() {
        return Err(OAuthError::Cancelled);
    }
    let store_read = store.clone();
    let starting = tokio::task::spawn_blocking(move || {
        Ok::<_, OAuthError>((
            store_read.read_state()?,
            store_read.provider_config_version()?,
        ))
    })
    .await
    .map_err(|_| OAuthError::Unavailable)??;
    let listener = CallbackListener::bind(params.port).await?;
    let pkce = contract::Pkce::generate();
    let state = contract::random_state();
    let challenge_started = Instant::now();
    let total_deadline = challenge_started + TOTAL_LOGIN_LIMIT;
    let browser_deadline = challenge_started + params.login_deadline.min(LOGIN_DEADLINE);
    let challenge = tokio::select! {
        biased;
        _ = cancel.changed() => return Err(OAuthError::Cancelled),
        result = tokio::time::timeout_at(browser_deadline, client.challenge(&pkce.challenge, &state)) =>
            result.map_err(|_| OAuthError::CallbackTimeout)??,
    };
    let client_id = contract::validate_authorization_url(
        &challenge.authorization_url,
        &state,
        &pkce.challenge,
        &challenge.nonce,
    )?;
    if let Some(expected) = contract::expected_client_id() {
        if client_id != expected {
            return Err(OAuthError::InvalidAuthorizationUrl);
        }
    }
    let outcome = {
        let url: Arc<str> = challenge.authorization_url.into();
        let handoff =
            open_authorization_link(opener.clone(), url, cancel.clone(), browser_deadline).await;
        if *cancel.borrow() {
            return Err(OAuthError::Cancelled);
        }
        let remaining = remaining_browser_budget(browser_deadline)?;
        handoff?;
        tokio::select! {
            biased;
            _ = cancel.changed() => return Err(OAuthError::Cancelled),
            result = listener.wait(&state, remaining, READ_TIMEOUT) => result?,
        }
    };
    if outcome.error.is_some() {
        return Err(OAuthError::AuthorizationDenied);
    }
    let code = outcome.code.ok_or(OAuthError::CallbackInvalid)?;
    if *cancel.borrow() {
        return Err(OAuthError::Cancelled);
    }
    remaining_browser_budget(browser_deadline)?;
    let exchange_deadline = (Instant::now() + params.exchange_deadline.min(EXCHANGE_DEADLINE))
        .min(challenge_started + CHALLENGE_PROOF_LIFETIME)
        .min(total_deadline);
    let issued = tokio::select! {
        biased;
        _ = cancel.changed() => return Err(OAuthError::Cancelled),
        result = tokio::time::timeout_at(
            exchange_deadline,
            client.exchange_code(&challenge.nonce, &code, &pkce.verifier),
        ) => result.map_err(|_| OAuthError::Timeout)??,
    };
    if *cancel.borrow() {
        return Err(OAuthError::Cancelled);
    }
    if Instant::now() >= exchange_deadline {
        return Err(OAuthError::Timeout);
    }
    Ok(pending::PendingLogin::new(
        store,
        starting,
        client_id,
        issued,
        params.provider_snapshot,
        total_deadline,
    ))
}

#[cfg(test)]
library_tests! {
mod tests {
    use super::super::client::TEST_IDENTITY_ENDPOINT;
    use super::super::store::OAuthStore;
    use super::super::test_support::{
        error_envelope, http_response, success_credentials, MemoryBackend, OAuthFixture,
    };
    use super::*;
    use std::sync::Mutex as StdMutex;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    use super::super::test_support::OAUTH_PORT_LOCK as PORT_LOCK;

    #[derive(Default)]
    struct RecordingOpener {
        opened: StdMutex<Vec<String>>,
    }
    impl BrowserOpener for RecordingOpener {
        fn open(&self, url: &str) -> Result<(), OAuthError> {
            self.opened.lock().unwrap().push(url.to_owned());
            Ok(())
        }
    }

    struct Harness {
        _dir: tempfile::TempDir,
        store: Arc<OAuthStore>,
        client: Arc<OAuthClient>,
        opener: Arc<RecordingOpener>,
        cancel: watch::Sender<bool>,
        rx: watch::Receiver<bool>,
    }

    async fn harness(fixture: &OAuthFixture) -> Harness {
        let dir = tempfile::tempdir().unwrap();
        let store = Arc::new(OAuthStore::new(
            dir.path(),
            Arc::new(MemoryBackend::default()),
        ));
        let client = TEST_IDENTITY_ENDPOINT.sync_scope(fixture.endpoint.clone(), || {
            Arc::new(OAuthClient::new("https://unused.invalid".into()))
        });
        let opener = Arc::new(RecordingOpener::default());
        let (cancel, rx) = watch::channel(false);
        Harness {
            _dir: dir,
            store,
            client,
            opener,
            cancel,
            rx,
        }
    }

    async fn wait_for_open(harness: &Harness) -> String {
        tokio::time::timeout(Duration::from_secs(5), async {
            loop {
                if let Some(url) = harness.opener.opened.lock().unwrap().first() {
                    return url.clone();
                }
                tokio::task::yield_now().await;
            }
        })
        .await
        .unwrap()
    }

    async fn browser_callback(port: u16, query: &str) {
        let mut socket = tokio::net::TcpStream::connect(("127.0.0.1", port))
            .await
            .unwrap();
        socket
            .write_all(
                format!("GET /callback?{query} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n").as_bytes(),
            )
            .await
            .unwrap();
        let mut response = Vec::new();
        let _ =
            tokio::time::timeout(Duration::from_secs(3), socket.read_to_end(&mut response)).await;
    }

    fn state_of(url: &str) -> String {
        reqwest::Url::parse(url)
            .unwrap()
            .query_pairs()
            .find(|(key, _)| key == "state")
            .unwrap()
            .1
            .into_owned()
    }

    #[tokio::test]
    async fn happy_path_commits_and_returns_only_safe_fields() {
        let _serial = PORT_LOCK.lock().await;
        let fixture = OAuthFixture::start().await;
        let expected_app = super::contract::expected_client_id().unwrap_or("4038181954510891234");
        *fixture.client_id.lock().await = expected_app.to_string();
        let harness = harness(&fixture).await;
        let login = tokio::spawn(run_login(
            harness.client.clone(),
            harness.store.clone(),
            harness.opener.clone(),
            LoginParams::default(),
            harness.rx.clone(),
        ));
        let url = wait_for_open(&harness).await;
        assert!(url.starts_with("https://signin.aliyun.com/oauth2/v1/auth?"));
        browser_callback(
            CALLBACK_PORT,
            &format!("state={}&code=code-1", state_of(&url)),
        )
        .await;
        let outcome = login.await.unwrap().unwrap();
        assert_eq!(outcome.generation, 1);
        assert_eq!(outcome.client_id, expected_app);
        let state = harness.store.read_state().unwrap();
        assert!(state.selected);
        assert_eq!(state.active.as_ref().unwrap().generation, 1);
        assert_eq!(
            state
                .confirmed_account(expected_app, None)
                .unwrap()
                .as_str(),
            "1234567890"
        );
        assert_eq!(
            harness.store.load_refresh(1).unwrap().as_deref(),
            Some("refresh-canary")
        );
        let bodies = fixture.bodies().await;
        {
            let requests = fixture.requests.lock().await;
            assert!(requests
                .iter()
                .any(|request| request.contains("/cosh-oauth/challenge")));
            assert!(requests
                .iter()
                .any(|request| request.contains("/cosh-oauth/credentials")));
        }
        let exchange = bodies
            .iter()
            .find(|body| body["grantType"] == "authorization_code")
            .unwrap();
        assert_eq!(exchange["code"], "code-1");
        assert!(exchange["codeVerifier"].as_str().unwrap().len() >= 43);
    }

    #[tokio::test]
    async fn changed_provider_config_before_commit_does_not_commit() {
        let _serial = PORT_LOCK.lock().await;
        let fixture = OAuthFixture::start().await;
        *fixture.client_id.lock().await = super::contract::expected_client_id()
            .unwrap_or("4038181954510891234")
            .into();
        let harness = harness(&fixture).await;
        let config_path = harness._dir.path().join("config.toml");
        std::fs::write(&config_path, "[ai]\nactive_provider = 'original'\n").unwrap();
        let starting = harness.store.read_state().unwrap();
        let login = tokio::spawn(run_login(
            harness.client.clone(),
            harness.store.clone(),
            harness.opener.clone(),
            LoginParams {
                provider_snapshot: Some("original".into()),
                ..Default::default()
            },
            harness.rx.clone(),
        ));
        let url = wait_for_open(&harness).await;
        std::fs::write(config_path, "[ai]\nactive_provider = 'chosen'\n").unwrap();
        browser_callback(
            CALLBACK_PORT,
            &format!("state={}&code=fixture", state_of(&url)),
        )
        .await;
        assert_eq!(login.await.unwrap(), Err(OAuthError::GenerationChanged));
        assert_eq!(harness.store.read_state().unwrap(), starting);
        assert!(harness.store.load_refresh(1).unwrap().is_none());
    }

    #[tokio::test]
    async fn live_login_stays_closed_before_challenge_or_handoff() {
        let fixture = OAuthFixture::start().await;
        let harness = harness(&fixture).await;
        let client = Arc::new(OAuthClient::new("https://unused.invalid".into()));
        assert_eq!(
            run_login(
                client,
                harness.store.clone(),
                harness.opener.clone(),
                LoginParams::default(),
                harness.rx.clone()
            )
            .await,
            Err(OAuthError::Unavailable)
        );
        assert!(harness.opener.opened.lock().unwrap().is_empty());
        assert!(!harness.store.read_state().unwrap().selected);
    }

    #[tokio::test]
    async fn exchanged_candidate_remains_uncommitted_after_login_deadline() {
        let _serial = PORT_LOCK.lock().await;
        let fixture = OAuthFixture::start().await;
        *fixture.client_id.lock().await = super::contract::expected_client_id()
            .unwrap_or("4038181954510891234")
            .into();
        let harness = harness(&fixture).await;
        let preparing = tokio::spawn(prepare_login(
            harness.client.clone(),
            harness.store.clone(),
            harness.opener.clone(),
            LoginParams::default(),
            harness.rx.clone(),
        ));
        let url = wait_for_open(&harness).await;
        browser_callback(
            CALLBACK_PORT,
            &format!("state={}&code=code-1", state_of(&url)),
        )
        .await;
        let pending = preparing.await.unwrap().unwrap();
        let before = harness.store.read_state().unwrap();
        assert!(!before.selected && before.active.is_none());
        assert!(harness.store.load_refresh(1).unwrap().is_none());
        assert!(!format!("{pending:?}").contains("refresh-canary"));
        tokio::time::pause();
        tokio::time::advance(TOTAL_LOGIN_LIMIT).await;
        assert_eq!(
            pending
                .finish(harness.rx.clone())
                .await
                .unwrap_err(),
            OAuthError::Timeout,
        );
        assert_eq!(harness.store.read_state().unwrap(), before);
        assert!(harness.store.load_refresh(1).unwrap().is_none());
    }

    #[tokio::test]
    async fn discarded_cancelled_or_superseded_candidate_preserves_current_login() {
        let _serial = PORT_LOCK.lock().await;
        for action in ["discard", "cancel", "switch"] {
            let fixture = OAuthFixture::start().await;
            let client_id = super::contract::expected_client_id().unwrap_or("4038181954510891234");
            *fixture.client_id.lock().await = client_id.into();
            let harness = harness(&fixture).await;
            harness
                .store
                .commit_login(
                    &harness.store.read_state().unwrap(),
                    client_id,
                    "old-refresh",
                    None,
                )
                .unwrap();
            let original = harness.store.read_state().unwrap();
            let preparing = tokio::spawn(prepare_login(
                harness.client.clone(),
                harness.store.clone(),
                harness.opener.clone(),
                LoginParams::default(),
                harness.rx.clone(),
            ));
            let url = wait_for_open(&harness).await;
            browser_callback(
                CALLBACK_PORT,
                &format!("state={}&code=code-1", state_of(&url)),
            )
            .await;
            let pending = preparing.await.unwrap().unwrap();
            assert_eq!(harness.store.read_state().unwrap(), original);
            match action {
                "discard" => drop(pending),
                "cancel" => {
                    harness.cancel.send(true).unwrap();
                    assert_eq!(
                        pending
                            .finish(harness.rx.clone())
                            .await
                            .unwrap_err(),
                        OAuthError::Cancelled
                    );
                }
                "switch" => {
                    harness
                        .store
                        .commit_login(&original, client_id, "winning-refresh", None)
                        .unwrap();
                    let winning = harness.store.read_state().unwrap();
                    assert_eq!(
                        pending
                            .finish(harness.rx.clone())
                            .await
                            .unwrap_err(),
                        OAuthError::GenerationChanged
                    );
                    assert_eq!(harness.store.read_state().unwrap(), winning);
                    assert_eq!(
                        harness.store.load_refresh(2).unwrap().as_deref(),
                        Some("winning-refresh")
                    );
                }
                _ => unreachable!(),
            }
            if action != "switch" {
                assert_eq!(harness.store.read_state().unwrap(), original);
                assert_eq!(
                    harness.store.load_refresh(1).unwrap().as_deref(),
                    Some("old-refresh")
                );
            }
            assert!(fixture
                .requests
                .lock()
                .await
                .iter()
                .all(|request| !request.contains(super::super::super::API_PATH)));
        }
    }

    #[tokio::test]
    async fn aborting_handoff_reaps_its_independent_helper() {
        use std::os::unix::fs::PermissionsExt;

        struct ProcessOpener(String);
        impl BrowserOpener for ProcessOpener {
            fn open(&self, _: &str) -> Result<(), OAuthError> {
                unreachable!()
            }

            fn open_with_cancel(
                &self,
                url: &str,
                cancel: watch::Receiver<bool>,
                deadline: Instant,
            ) -> Result<(), OAuthError> {
                handoff::run_handoff_with_cancel(
                    &self.0,
                    url,
                    deadline.into_std(),
                    Some(cancel),
                )
            }
        }

        let directory = tempfile::tempdir().unwrap();
        let executable = directory.path().join("handoff-helper");
        let pid_file = directory.path().join("helper-pid");
        std::fs::write(
            &executable,
            format!(
                "#!/bin/sh\nprintf '%s' \"$$\" > '{}'\nexec /bin/sleep 30\n",
                pid_file.display()
            ),
        )
        .unwrap();
        std::fs::set_permissions(&executable, std::fs::Permissions::from_mode(0o700)).unwrap();
        let (cancel, receiver) = watch::channel(false);
        let task = tokio::spawn(open_authorization_link(
            Arc::new(ProcessOpener(executable.to_str().unwrap().into())),
            Arc::from("synthetic-link"),
            receiver,
            Instant::now() + Duration::from_secs(10),
        ));
        let pid: i32 = tokio::time::timeout(Duration::from_secs(3), async {
            loop {
                if let Ok(text) = std::fs::read_to_string(&pid_file) {
                    if let Ok(pid) = text.parse() {
                        break pid;
                    }
                }
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
        })
        .await
        .unwrap();
        task.abort();
        assert!(task.await.unwrap_err().is_cancelled());
        let process = nix::unistd::Pid::from_raw(pid);
        let reaped = tokio::time::timeout(Duration::from_secs(2), async {
            loop {
                if nix::sys::signal::kill(process, None) == Err(nix::errno::Errno::ESRCH) {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
        })
        .await
        .is_ok();
        let _ = cancel.send(true);
        if !reaped {
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        assert!(
            reaped,
            "aborted handoff left its independent helper running"
        );
    }

    #[tokio::test]
    async fn cancellation_during_browser_handoff_does_not_exchange_or_commit() {
        struct WaitingOpener {
            entered: Arc<std::sync::atomic::AtomicBool>,
            stopped: Arc<std::sync::atomic::AtomicBool>,
        }
        impl BrowserOpener for WaitingOpener {
            fn open(&self, _: &str) -> Result<(), OAuthError> {
                Err(OAuthError::BrowserUnavailable)
            }
            fn open_with_cancel(
                &self,
                _: &str,
                cancel: watch::Receiver<bool>,
                _: Instant,
            ) -> Result<(), OAuthError> {
                self.entered
                    .store(true, std::sync::atomic::Ordering::SeqCst);
                let deadline = std::time::Instant::now() + Duration::from_secs(3);
                while !*cancel.borrow() {
                    if std::time::Instant::now() >= deadline {
                        return Err(OAuthError::BrowserUnavailable);
                    }
                    std::thread::sleep(Duration::from_millis(5));
                }
                self.stopped
                    .store(true, std::sync::atomic::Ordering::SeqCst);
                Err(OAuthError::Cancelled)
            }
        }
        let _serial = PORT_LOCK.lock().await;
        let fixture = OAuthFixture::start().await;
        *fixture.client_id.lock().await = super::contract::expected_client_id()
            .unwrap_or("4038181954510891234")
            .to_owned();
        let harness = harness(&fixture).await;
        let entered = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let stopped = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let task = tokio::spawn(run_login(
            harness.client.clone(),
            harness.store.clone(),
            Arc::new(WaitingOpener {
                entered: entered.clone(),
                stopped: stopped.clone(),
            }),
            LoginParams::default(),
            harness.rx.clone(),
        ));
        tokio::time::timeout(Duration::from_secs(3), async {
            while !entered.load(std::sync::atomic::Ordering::SeqCst) {
                tokio::task::yield_now().await;
            }
        })
        .await
        .unwrap();
        harness.cancel.send(true).unwrap();
        assert_eq!(task.await.unwrap(), Err(OAuthError::Cancelled));
        assert!(stopped.load(std::sync::atomic::Ordering::SeqCst));
        assert!(harness.store.read_state().unwrap().active.is_none());
        assert_eq!(
            fixture.requests.lock().await.len(),
            1,
            "cancelled handoff must not exchange the code"
        );
        assert!(CallbackListener::bind(CALLBACK_PORT).await.is_ok());
    }

    #[tokio::test]
    async fn cancel_releases_the_port_and_commits_nothing() {
        let _serial = PORT_LOCK.lock().await;
        let fixture = OAuthFixture::start().await;
        *fixture.client_id.lock().await = super::contract::expected_client_id()
            .unwrap_or("4038181954510891234")
            .to_string();
        let harness = harness(&fixture).await;
        let login = tokio::spawn(run_login(
            harness.client.clone(),
            harness.store.clone(),
            harness.opener.clone(),
            LoginParams::default(),
            harness.rx.clone(),
        ));
        wait_for_open(&harness).await;
        harness.cancel.send(true).unwrap();
        assert!(matches!(login.await.unwrap(), Err(OAuthError::Cancelled)));
        assert!(harness.store.read_state().unwrap().active.is_none());
        assert!(
            CallbackListener::bind(CALLBACK_PORT).await.is_ok(),
            "port must be released"
        );
    }

    #[tokio::test]
    async fn port_in_use_fails_before_any_challenge() {
        let _serial = PORT_LOCK.lock().await;
        let _occupied = tokio::net::TcpListener::bind(("127.0.0.1", CALLBACK_PORT))
            .await
            .unwrap();
        let fixture = OAuthFixture::start().await;
        let harness = harness(&fixture).await;
        let error = run_login(
            harness.client.clone(),
            harness.store.clone(),
            harness.opener.clone(),
            LoginParams::default(),
            harness.rx.clone(),
        )
        .await
        .unwrap_err();
        assert_eq!(error, OAuthError::PortInUse);
        assert!(fixture.requests.lock().await.is_empty());
        assert!(harness.opener.opened.lock().unwrap().is_empty());
    }

    #[tokio::test]
    async fn matched_denial_terminates_without_commit() {
        let _serial = PORT_LOCK.lock().await;
        let fixture = OAuthFixture::start().await;
        *fixture.client_id.lock().await = super::contract::expected_client_id()
            .unwrap_or("4038181954510891234")
            .to_string();
        let harness = harness(&fixture).await;
        let login = tokio::spawn(run_login(
            harness.client.clone(),
            harness.store.clone(),
            harness.opener.clone(),
            LoginParams::default(),
            harness.rx.clone(),
        ));
        let url = wait_for_open(&harness).await;
        browser_callback(
            CALLBACK_PORT,
            &format!("state={}&error=access_denied", state_of(&url)),
        )
        .await;
        assert!(matches!(
            login.await.unwrap(),
            Err(OAuthError::AuthorizationDenied)
        ));
        assert!(harness.store.read_state().unwrap().active.is_none());
    }

    #[tokio::test]
    async fn unvalidated_url_never_reaches_the_browser() {
        let _serial = PORT_LOCK.lock().await;
        let fixture = OAuthFixture::start().await;
        *fixture.challenge_response.lock().await = http_response(
            "200 OK",
            &serde_json::json!({"code":"Success","success":true,"data":{
                "nonce":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                "authorizationUrl":"https://evil.example/oauth2/v1/auth"}})
            .to_string(),
        );
        let harness = harness(&fixture).await;
        let error = run_login(
            harness.client.clone(),
            harness.store.clone(),
            harness.opener.clone(),
            LoginParams::default(),
            harness.rx.clone(),
        )
        .await
        .unwrap_err();
        assert_eq!(error, OAuthError::InvalidAuthorizationUrl);
        assert!(harness.opener.opened.lock().unwrap().is_empty());
        assert!(CallbackListener::bind(CALLBACK_PORT).await.is_ok());
    }

    #[tokio::test]
    async fn exchange_timeout_leaves_no_commit() {
        let _serial = PORT_LOCK.lock().await;
        let fixture = OAuthFixture::start().await;
        *fixture.client_id.lock().await = super::contract::expected_client_id()
            .unwrap_or("4038181954510891234")
            .to_string();
        fixture
            .credentials_gate
            .acquire_many(100)
            .await
            .unwrap()
            .forget();
        let harness = harness(&fixture).await;
        let login = tokio::spawn(run_login(
            harness.client.clone(),
            harness.store.clone(),
            harness.opener.clone(),
            LoginParams {
                exchange_deadline: Duration::from_millis(100),
                ..Default::default()
            },
            harness.rx.clone(),
        ));
        let url = wait_for_open(&harness).await;
        browser_callback(
            CALLBACK_PORT,
            &format!("state={}&code=code-1", state_of(&url)),
        )
        .await;
        assert!(matches!(login.await.unwrap(), Err(OAuthError::Timeout)));
        assert!(harness.store.read_state().unwrap().active.is_none());
    }

    #[tokio::test]
    async fn concurrent_login_commit_keeps_the_winner() {
        let _serial = PORT_LOCK.lock().await;
        let fixture = OAuthFixture::start().await;
        *fixture.client_id.lock().await = super::contract::expected_client_id()
            .unwrap_or("4038181954510891234")
            .to_string();
        let harness = harness(&fixture).await;
        let login = tokio::spawn(run_login(
            harness.client.clone(),
            harness.store.clone(),
            harness.opener.clone(),
            LoginParams::default(),
            harness.rx.clone(),
        ));
        let url = wait_for_open(&harness).await;
        let starting = harness.store.read_state().unwrap();
        harness
            .store
            .commit_login(&starting, "other-client", "other-refresh", None)
            .unwrap();
        browser_callback(
            CALLBACK_PORT,
            &format!("state={}&code=code-1", state_of(&url)),
        )
        .await;
        assert!(matches!(
            login.await.unwrap(),
            Err(OAuthError::GenerationChanged)
        ));
        let state = harness.store.read_state().unwrap();
        assert_eq!(state.active.as_ref().unwrap().client_id, "other-client");
        assert_eq!(
            harness.store.load_refresh(1).unwrap().as_deref(),
            Some("other-refresh")
        );
    }

    #[tokio::test]
    async fn first_issue_without_refresh_token_is_invalid() {
        let _serial = PORT_LOCK.lock().await;
        let fixture = OAuthFixture::start().await;
        *fixture.credentials_response.lock().await =
            http_response("200 OK", &success_credentials(900, false));
        *fixture.client_id.lock().await = super::contract::expected_client_id()
            .unwrap_or("4038181954510891234")
            .to_string();
        let harness = harness(&fixture).await;
        let login = tokio::spawn(run_login(
            harness.client.clone(),
            harness.store.clone(),
            harness.opener.clone(),
            LoginParams::default(),
            harness.rx.clone(),
        ));
        let url = wait_for_open(&harness).await;
        browser_callback(
            CALLBACK_PORT,
            &format!("state={}&code=code-1", state_of(&url)),
        )
        .await;
        assert!(matches!(
            login.await.unwrap(),
            Err(OAuthError::InvalidResponse)
        ));
        assert!(harness.store.read_state().unwrap().active.is_none());
    }

    #[tokio::test]
    async fn first_issue_not_activated_delivers_no_login_and_asks_new_challenge() {
        let _serial = PORT_LOCK.lock().await;
        let fixture = OAuthFixture::start().await;
        *fixture.credentials_response.lock().await = http_response(
            "200 OK",
            &error_envelope("Sysom.Identity.SysomNotActivated"),
        );
        *fixture.client_id.lock().await = super::contract::expected_client_id()
            .unwrap_or("4038181954510891234")
            .to_string();
        let harness = harness(&fixture).await;
        let login = tokio::spawn(run_login(
            harness.client.clone(),
            harness.store.clone(),
            harness.opener.clone(),
            LoginParams::default(),
            harness.rx.clone(),
        ));
        let url = wait_for_open(&harness).await;
        browser_callback(
            CALLBACK_PORT,
            &format!("state={}&code=code-1", state_of(&url)),
        )
        .await;
        assert!(matches!(
            login.await.unwrap(),
            Err(OAuthError::SysomNotActivated)
        ));
        let state = harness.store.read_state().unwrap();
        assert!(
            state.active.is_none(),
            "not-activated first issue must not deliver a login"
        );
        assert!(!state.selected);
    }

    #[tokio::test]
    async fn login_deadline_expires_without_callback() {
        let _serial = PORT_LOCK.lock().await;
        let fixture = OAuthFixture::start().await;
        *fixture.client_id.lock().await = super::contract::expected_client_id()
            .unwrap_or("4038181954510891234")
            .to_string();
        let harness = harness(&fixture).await;
        let error = run_login(
            harness.client.clone(),
            harness.store.clone(),
            harness.opener.clone(),
            LoginParams {
                login_deadline: Duration::from_millis(150),
                ..Default::default()
            },
            harness.rx.clone(),
        )
        .await
        .unwrap_err();
        assert_eq!(error, OAuthError::CallbackTimeout);
    }

    #[tokio::test]
    async fn callback_queued_during_slow_handoff_does_not_extend_browser_budget() {
        struct SlowOpener(Arc<RecordingOpener>);
        impl BrowserOpener for SlowOpener {
            fn open(&self, url: &str) -> Result<(), OAuthError> {
                self.0.open(url)?;
                std::thread::sleep(Duration::from_millis(600));
                Ok(())
            }
        }
        let _serial = PORT_LOCK.lock().await;
        let fixture = OAuthFixture::start().await;
        *fixture.client_id.lock().await = super::contract::expected_client_id()
            .unwrap_or("4038181954510891234")
            .to_string();
        let harness = harness(&fixture).await;
        let login = tokio::spawn(prepare_login(
            harness.client.clone(),
            harness.store.clone(),
            Arc::new(SlowOpener(harness.opener.clone())),
            LoginParams {
                login_deadline: Duration::from_millis(500),
                ..Default::default()
            },
            harness.rx.clone(),
        ));
        let url = wait_for_open(&harness).await;
        let mut socket = tokio::net::TcpStream::connect(("127.0.0.1", CALLBACK_PORT))
            .await
            .unwrap();
        socket
            .write_all(
                format!(
                    "GET /callback?state={}&code=synthetic HTTP/1.1\r\nHost: localhost\r\n\r\n",
                    state_of(&url)
                )
                .as_bytes(),
            )
            .await
            .unwrap();
        assert_eq!(
            login.await.unwrap().unwrap_err(),
            OAuthError::CallbackTimeout
        );
        assert_eq!(
            fixture.requests.lock().await.len(),
            1,
            "expired handoff must not exchange a queued code"
        );
        assert!(!harness.store.read_state().unwrap().selected);
        assert!(CallbackListener::bind(CALLBACK_PORT).await.is_ok());
    }

    #[cfg(feature = "oauth-pre")]
    #[tokio::test]
    async fn pre_profile_rejects_a_foreign_application() {
        let _serial = PORT_LOCK.lock().await;
        let fixture = OAuthFixture::start().await;
        let harness = harness(&fixture).await;
        let error = run_login(
            harness.client.clone(),
            harness.store.clone(),
            harness.opener.clone(),
            LoginParams::default(),
            harness.rx.clone(),
        )
        .await
        .unwrap_err();
        assert_eq!(error, OAuthError::InvalidAuthorizationUrl);
        assert!(harness.opener.opened.lock().unwrap().is_empty());
        assert!(harness.store.read_state().unwrap().active.is_none());
    }

    /// Real-machine browser handoff canary using a temporary URL argument.
    #[cfg(any(target_os = "linux", target_os = "macos"))]
    #[tokio::test]
    #[ignore = "provisioned pre-release OAuth acceptance; requires independent login/route/macOS desktop"]
    async fn system_browser_handoff_canary() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = tokio::spawn(async move {
            let (mut socket, _) = listener.accept().await.unwrap();
            let mut buffer = [0u8; 4096];
            let read = socket.read(&mut buffer).await.unwrap();
            let request = String::from_utf8_lossy(&buffer[..read]).into_owned();
            let body = "cosh oauth browser handoff canary - you can close this tab";
            let _ = socket.write_all(
                format!("HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).as_bytes(),
            ).await;
            request
        });
        let url = format!("http://127.0.0.1:{port}/cosh-oauth-canary");
        let opener = SystemBrowserOpener;
        let opened = tokio::task::spawn_blocking(move || opener.open(&url))
            .await
            .unwrap();
        opened.unwrap();
        let request = tokio::time::timeout(Duration::from_secs(20), server)
            .await
            .expect("browser did not reach the local canary page")
            .unwrap();
        assert!(request.starts_with("GET /cosh-oauth-canary "), "{request}");
    }

}
}
