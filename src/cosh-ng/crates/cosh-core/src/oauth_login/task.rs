use std::io::Write;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

use serde_json::{json, Value};
use tokio::io::AsyncReadExt;
use tokio::sync::watch;

use crate::provider::sysom::oauth::client::OAuthClient;
use crate::provider::sysom::oauth::contract::OAuthError;
use crate::provider::sysom::oauth::login::{
    run_login, BrowserOpener, LoginParams, SystemBrowserOpener,
};

#[cfg(test)]
tokio::task_local! {
    static TEST_OPENER: Arc<dyn BrowserOpener>;
    static TEST_PARENT_WATCH_DISABLED: bool;
}

#[cfg(test)]
pub(super) fn fixture_available() -> bool {
    TEST_OPENER.try_with(|_| ()).is_ok()
        && crate::provider::sysom::oauth::client::TEST_IDENTITY_ENDPOINT
            .try_with(|_| ())
            .is_ok()
        && crate::auth::oauth::TEST_BACKEND.try_with(|_| ()).is_ok()
        && crate::auth::oauth::TEST_CONFIG_DIR.try_with(|_| ()).is_ok()
}

struct Handoff {
    opener: Arc<dyn BrowserOpener>,
    commit_planned: AtomicBool,
}

fn emit(value: Value) -> Result<(), OAuthError> {
    let mut out = std::io::stdout().lock();
    writeln!(out, "{value}")
        .and_then(|()| out.flush())
        .map_err(|_| OAuthError::Cancelled)
}

impl BrowserOpener for Handoff {
    fn open(&self, url: &str) -> Result<(), OAuthError> {
        self.opener.open(url)
    }

    fn open_with_cancel(
        &self,
        url: &str,
        cancel: watch::Receiver<bool>,
        deadline: tokio::time::Instant,
    ) -> Result<(), OAuthError> {
        self.opener.open_with_cancel(url, cancel, deadline)?;
        emit(json!({"phase":"waiting"}))
    }

    fn commit_planned(
        &self,
        plan: &crate::provider::sysom::oauth::store::CommitPlan,
    ) -> Result<(), OAuthError> {
        self.commit_planned.store(true, Ordering::Release);
        emit(json!({"phase":"saving","plan":plan}))
    }
}

pub(super) async fn run(workspace: &std::path::Path) {
    let (cancel, receiver) = watch::channel(false);
    if super::TASK_CANCEL.set(cancel.clone()).is_err() {
        let _ = emit(json!({"phase":"failed","code":OAuthError::Cancelled.code()}));
        return;
    }
    let mut terminate =
        match tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()) {
            Ok(signal) => signal,
            Err(_) => {
                let _ = emit(json!({"phase":"failed","code":OAuthError::Unavailable.code()}));
                return;
            }
        };
    let parent = crate::parent_watch::ParentWatch::spawn();
    #[cfg(test)]
    let parent_disabled = TEST_PARENT_WATCH_DISABLED
        .try_with(|disabled| *disabled)
        .unwrap_or(false);
    let stopped = cancel.clone();
    let parent_watcher = tokio::spawn(async move {
        let parent_notified = async {
            #[cfg(test)]
            if parent_disabled {
                std::future::pending::<()>().await;
            }
            parent.notified().await;
        };
        tokio::select! {
            _ = terminate.recv() => {},
            _ = parent_notified => {},
        }
        let _ = stopped.send(true);
    });
    let opener: Arc<dyn BrowserOpener> = Arc::new(SystemBrowserOpener);
    #[cfg(test)]
    let opener = TEST_OPENER.try_with(Clone::clone).unwrap_or(opener);
    let handoff = Arc::new(Handoff {
        opener,
        commit_planned: AtomicBool::new(false),
    });
    let reader = tokio::spawn(async move {
        let mut input = tokio::io::stdin();
        let mut bytes = [0; 1];
        let _ = input.read(&mut bytes).await;
        let _ = cancel.send(true);
    });
    let config = crate::config::CoreConfig::load_for_workspace(workspace);
    let result = run_login(
        Arc::new(OAuthClient::new(crate::auth::oauth::sysom_base())),
        crate::auth::oauth::store(),
        handoff.clone(),
        LoginParams {
            provider_snapshot: config.ai.active_provider,
            ..Default::default()
        },
        receiver,
    )
    .await;
    reader.abort();
    parent_watcher.abort();
    let _ = parent_watcher.await;
    let frame = match result {
        Ok(outcome) => match outcome.domain {
            Some(domain) => json!({"phase":"done","generation":outcome.generation,"domain":domain}),
            None => json!({"phase":"failed","code":OAuthError::StateUnavailable.code()}),
        },
        Err(error) => {
            json!({"phase":"failed","code":error.code(),"commit_not_started":!handoff.commit_planned.load(Ordering::Acquire)})
        }
    };
    let _ = emit(frame);
}

#[cfg(test)]
mod subprocess_tests;
