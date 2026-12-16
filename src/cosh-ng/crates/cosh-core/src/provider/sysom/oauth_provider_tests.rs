//! OAuth source integration: ACS3 reuse, failure mapping, no AK fallback.

use super::oauth::client::TEST_IDENTITY_ENDPOINT;
use super::oauth::manager::OAuthCredentialManager;
use super::oauth::store::OAuthStore;
use super::oauth::test_support::{error_envelope, http_response, MemoryBackend, OAuthFixture};
use super::*;
use futures::StreamExt;
use std::sync::Arc;

struct Harness {
    _dir: tempfile::TempDir,
    store: Arc<OAuthStore>,
    provider: SysomProvider,
}

async fn harness(fixture: &OAuthFixture, logged_in: bool) -> Harness {
    let dir = tempfile::tempdir().unwrap();
    let store = Arc::new(OAuthStore::new(
        dir.path(),
        Arc::new(MemoryBackend::default()),
    ));
    if logged_in {
        let starting = store.read_state().unwrap();
        store
            .commit_login(&starting, "client-1", "refresh-canary", None)
            .unwrap();
    }
    let generation = store
        .read_state()
        .unwrap()
        .active
        .map(|login| login.generation)
        .unwrap_or(1);
    let client = TEST_IDENTITY_ENDPOINT.sync_scope(fixture.endpoint.clone(), || {
        Arc::new(super::oauth::client::OAuthClient::new(
            "https://unused.invalid".into(),
        ))
    });
    let manager = Arc::new(OAuthCredentialManager::new(
        client,
        store.clone(),
        generation,
    ));
    let provider = TEST_COPILOT_ENDPOINT.sync_scope(fixture.endpoint.clone(), || {
        SysomProvider::from_oauth(
            manager,
            &format!("https://{}", super::oauth::contract::bound_host()),
        )
        .unwrap()
    });
    Harness {
        _dir: dir,
        store,
        provider,
    }
}

async fn events(provider: &SysomProvider) -> Vec<GenerateEvent> {
    provider
        .generate(&[Message::user("hello")], &[], &GenerateConfig::default())
        .await
        .unwrap()
        .collect()
        .await
}

#[tokio::test]
async fn streams_sse_signed_with_the_oauth_sts() {
    let fixture = OAuthFixture::start().await;
    let harness = harness(&fixture, true).await;
    let events = events(&harness.provider).await;
    assert!(
        matches!(events.as_slice(), [GenerateEvent::RequestAccepted, GenerateEvent::TextDelta(text), GenerateEvent::MessageEnd] if text == "oauth-answer"),
        "{events:?}"
    );
    let requests = fixture.requests.lock().await;
    let model = requests
        .iter()
        .find(|request| request.contains(super::API_PATH))
        .unwrap();
    assert!(model.contains("Credential=STS.test,"));
    assert!(model.contains("x-acs-security-token: token-canary"));
    assert!(model.contains("x-acs-action: GenerateCopilotStreamResponse"));
    let refreshes = requests
        .iter()
        .filter(|request| request.contains("/cosh-oauth/credentials"))
        .count();
    assert_eq!(refreshes, 1);
}

#[tokio::test]
async fn json_error_with_missing_or_misleading_content_type_is_not_success() {
    for content_type in [
        "",
        "Content-Type: text/event-stream\r\n",
        "Content-Type: application/json\r\n",
    ] {
        let fixture = OAuthFixture::start().await;
        let payload = r#"{"code":"Forbidden","requestId":"req-json","message":"secret-canary"}"#;
        *fixture.model_response.lock().await = format!("HTTP/1.1 200 OK\r\n{content_type}Content-Length: {}\r\nConnection: close\r\n\r\n{payload}", payload.len());
        let harness = harness(&fixture, true).await;
        let events = events(&harness.provider).await;
        assert!(events.iter().any(|event| matches!(event, GenerateEvent::ProviderFailure(failure) if failure.code == "Forbidden" && failure.request_id.as_deref() == Some("req-json") && failure.dispatch == DispatchState::Unknown)), "{events:?}");
        assert!(
            !events.iter().any(|event| matches!(
                event,
                GenerateEvent::MessageEnd | GenerateEvent::TextDelta(_)
            )),
            "{events:?}"
        );
        assert!(!format!("{events:?}").contains("canary"));
        assert!(
            harness.store.read_state().unwrap().active.is_some(),
            "business error must not delete OAuth login"
        );
        assert_eq!(
            fixture
                .requests
                .lock()
                .await
                .iter()
                .filter(|request| request.contains(super::API_PATH))
                .count(),
            1,
            "business request must not be replayed"
        );
    }
}

#[tokio::test]
async fn entitlement_unavailable_keeps_login_and_reports_dependency_failure() {
    let fixture = OAuthFixture::start().await;
    *fixture.model_response.lock().await = http_response(
        "200 OK",
        r#"{"code":"Sysom.EntitlementUnavailable","request_id":"req-entitlement","httpStatusCode":503,"message":"secret-canary"}"#,
    );
    let harness = harness(&fixture, true).await;
    let output = events(&harness.provider).await;
    assert!(
        matches!(output.as_slice(), [GenerateEvent::ProviderFailure(failure)] if failure.code == "Sysom.EntitlementUnavailable" && failure.kind == ProviderFailureKind::Transport && failure.request_id.as_deref() == Some("req-entitlement") && failure.dispatch == DispatchState::NotDispatched),
        "{output:?}"
    );
    assert!(harness.store.read_state().unwrap().active.is_some());
    assert_eq!(
        fixture
            .requests
            .lock()
            .await
            .iter()
            .filter(|request| request.contains(super::API_PATH))
            .count(),
        1
    );
}

#[tokio::test]
async fn not_logged_in_never_touches_model_or_environment_ak() {
    let fixture = OAuthFixture::start().await;
    let harness = harness(&fixture, false).await;
    let events = events(&harness.provider).await;
    assert!(
        matches!(events.as_slice(), [GenerateEvent::ProviderFailure(failure)] if failure.code == "Cosh.OAuth.NotLoggedIn" && failure.kind == ProviderFailureKind::Identity && failure.dispatch == DispatchState::NotDispatched),
        "{events:?}"
    );
    assert!(fixture.requests.lock().await.is_empty());
}

#[tokio::test]
async fn refresh_finishing_after_external_switch_or_logout_never_sends() {
    for (logout, denied) in [(false, false), (true, false), (false, true)] {
        let fixture = OAuthFixture::start().await;
        if denied {
            *fixture.credentials_response.lock().await =
                http_response("200 OK", &error_envelope("Sysom.Identity.PermissionDenied"));
        }
        fixture
            .credentials_gate
            .acquire_many(100)
            .await
            .unwrap()
            .forget();
        let harness = harness(&fixture, true).await;
        let store = harness.store.clone();
        let waiter = tokio::spawn(async move {
            let output = events(&harness.provider).await;
            (harness, output)
        });
        fixture.wait_for_credentials().await;
        if logout {
            store.commit_logout().unwrap();
        } else {
            let starting = store.read_state().unwrap();
            store
                .commit_login(&starting, "client-1", "next-refresh-canary", None)
                .unwrap();
        }
        fixture.credentials_gate.add_permits(1);
        let (_harness, output) = waiter.await.unwrap();
        let expected = if logout {
            "Cosh.OAuth.NotLoggedIn"
        } else {
            "Cosh.OAuth.GenerationChanged"
        };
        assert!(
            matches!(output.as_slice(), [GenerateEvent::ProviderFailure(failure)] if failure.code == expected && failure.dispatch == DispatchState::NotDispatched),
            "{output:?}"
        );
        assert!(fixture
            .requests
            .lock()
            .await
            .iter()
            .all(|request| !request.contains(super::API_PATH)));
        let state = store.read_state().unwrap();
        if logout {
            assert!(!state.selected && state.active.is_none());
        } else {
            assert_eq!(state.active.unwrap().generation, 2);
            assert_eq!(
                store.load_refresh(2).unwrap().as_deref(),
                Some("next-refresh-canary")
            );
        }
    }
}

#[tokio::test]
async fn cached_lease_after_external_switch_or_logout_never_sends_again() {
    for logout in [false, true] {
        let fixture = OAuthFixture::start().await;
        let harness = harness(&fixture, true).await;
        assert!(events(&harness.provider)
            .await
            .iter()
            .any(|event| matches!(event, GenerateEvent::TextDelta(_))));
        fixture.requests.lock().await.clear();
        if logout {
            harness.store.commit_logout().unwrap();
        } else {
            let starting = harness.store.read_state().unwrap();
            harness
                .store
                .commit_login(&starting, "client-1", "next-refresh-canary", None)
                .unwrap();
        }
        let output = events(&harness.provider).await;
        let expected = if logout {
            "Cosh.OAuth.NotLoggedIn"
        } else {
            "Cosh.OAuth.GenerationChanged"
        };
        assert!(
            matches!(output.as_slice(), [GenerateEvent::ProviderFailure(failure)] if failure.code == expected && failure.dispatch == DispatchState::NotDispatched),
            "{output:?}"
        );
        assert!(fixture.requests.lock().await.is_empty());
    }
}

#[tokio::test]
async fn cached_provider_rejects_a_recreated_same_generation_login_slot() {
    let fixture = OAuthFixture::start().await;
    let harness = harness(&fixture, true).await;
    assert!(events(&harness.provider)
        .await
        .iter()
        .any(|event| matches!(event, GenerateEvent::TextDelta(_))));
    fixture.requests.lock().await.clear();
    std::fs::remove_file(
        harness
            ._dir
            .path()
            .join(super::oauth::contract::state_file_name()),
    )
    .unwrap();
    harness
        .store
        .commit_login(
            &harness.store.read_state().unwrap(),
            "client-1",
            "replacement-refresh",
            None,
        )
        .unwrap();
    assert_eq!(
        harness
            .store
            .read_state()
            .unwrap()
            .active
            .unwrap()
            .generation,
        1
    );
    let output = events(&harness.provider).await;
    assert!(
        matches!(output.as_slice(), [GenerateEvent::ProviderFailure(failure)] if failure.code == "Cosh.OAuth.GenerationChanged" && failure.dispatch == DispatchState::NotDispatched),
        "{output:?}"
    );
    assert!(fixture.requests.lock().await.is_empty());
}

#[tokio::test]
async fn late_refresh_after_same_generation_slot_replacement_cannot_send_or_deactivate() {
    for denied in [false, true] {
        let fixture = OAuthFixture::start().await;
        fixture
            .credentials_gate
            .acquire_many(100)
            .await
            .unwrap()
            .forget();
        if denied {
            *fixture.credentials_response.lock().await =
                http_response("200 OK", &error_envelope("Sysom.Identity.PermissionDenied"));
        }
        let harness = harness(&fixture, true).await;
        let store = harness.store.clone();
        let path = harness
            ._dir
            .path()
            .join(super::oauth::contract::state_file_name());
        let waiter = tokio::spawn(async move { (events(&harness.provider).await, harness) });
        fixture.wait_for_credentials().await;
        std::fs::remove_file(path).unwrap();
        store
            .commit_login(
                &store.read_state().unwrap(),
                "client-1",
                "replacement-refresh",
                None,
            )
            .unwrap();
        let winning = store.read_state().unwrap();
        fixture.credentials_gate.add_permits(1);
        let (output, _harness) = waiter.await.unwrap();
        assert!(
            matches!(output.as_slice(), [GenerateEvent::ProviderFailure(failure)] if failure.code == "Cosh.OAuth.GenerationChanged" && failure.dispatch == DispatchState::NotDispatched),
            "{output:?}"
        );
        assert_eq!(store.read_state().unwrap(), winning);
        assert_eq!(
            store.load_refresh(1).unwrap().as_deref(),
            Some("replacement-refresh")
        );
        assert!(fixture
            .requests
            .lock()
            .await
            .iter()
            .all(|request| !request.contains(super::API_PATH)));
    }
}

#[tokio::test]
async fn prepared_request_rechecks_generation_immediately_before_send() {
    let fixture = OAuthFixture::start().await;
    let harness = harness(&fixture, true).await;
    let CredentialSource::OAuth(manager) = &harness.provider.source else {
        panic!("expected OAuth provider");
    };
    let lease = manager.ensure().await.unwrap();
    fixture.requests.lock().await.clear();
    let starting = harness.store.read_state().unwrap();
    harness
        .store
        .commit_login(&starting, "client-1", "next-refresh-canary", None)
        .unwrap();
    let output: Vec<_> = harness
        .provider
        .send_oauth_request(b"{}", lease, manager.clone())
        .await
        .unwrap()
        .collect()
        .await;
    assert!(
        matches!(output.as_slice(), [GenerateEvent::ProviderFailure(failure)] if failure.code == "Cosh.OAuth.GenerationChanged" && failure.dispatch == DispatchState::NotDispatched),
        "{output:?}"
    );
    assert!(fixture.requests.lock().await.is_empty());
}

#[tokio::test]
async fn cached_lease_with_unreadable_state_fails_without_dispatch() {
    let fixture = OAuthFixture::start().await;
    let harness = harness(&fixture, true).await;
    assert!(events(&harness.provider)
        .await
        .iter()
        .any(|event| matches!(event, GenerateEvent::TextDelta(_))));
    fixture.requests.lock().await.clear();
    std::fs::write(
        harness
            ._dir
            .path()
            .join(super::oauth::contract::state_file_name()),
        b"invalid-state",
    )
    .unwrap();
    let output = events(&harness.provider).await;
    assert!(
        matches!(output.as_slice(), [GenerateEvent::ProviderFailure(failure)] if failure.code == "Cosh.OAuth.StateUnavailable" && failure.dispatch == DispatchState::NotDispatched),
        "{output:?}"
    );
    assert!(fixture.requests.lock().await.is_empty());
}

#[tokio::test]
async fn permission_denied_maps_and_deactivates_but_keeps_selection() {
    let fixture = OAuthFixture::start().await;
    *fixture.credentials_response.lock().await =
        http_response("200 OK", &error_envelope("Sysom.Identity.PermissionDenied"));
    let harness = harness(&fixture, true).await;
    let events = events(&harness.provider).await;
    assert!(
        matches!(events.as_slice(), [GenerateEvent::ProviderFailure(failure)] if failure.code == "Sysom.Identity.PermissionDenied" && failure.kind == ProviderFailureKind::PermissionDenied),
        "{events:?}"
    );
    let state = harness.store.read_state().unwrap();
    assert!(state.active.is_none());
    assert!(state.selected, "deactivation must keep the OAuth selection");
    assert!(fixture
        .requests
        .lock()
        .await
        .iter()
        .all(|request| !request.contains(super::API_PATH)));
}

#[tokio::test]
async fn not_activated_pauses_with_activation_failure_and_keeps_login() {
    let fixture = OAuthFixture::start().await;
    *fixture.credentials_response.lock().await = http_response(
        "200 OK",
        &error_envelope("Sysom.Identity.SysomNotActivated"),
    );
    let harness = harness(&fixture, true).await;
    let events = events(&harness.provider).await;
    assert!(
        matches!(events.as_slice(), [GenerateEvent::ProviderFailure(failure)] if failure.kind == ProviderFailureKind::ActivationRequired),
        "{events:?}"
    );
    assert_eq!(
        harness.store.load_refresh(1).unwrap().as_deref(),
        Some("refresh-canary")
    );
}

#[tokio::test]
async fn expired_sts_invalidates_and_the_next_request_refreshes_without_replay() {
    let fixture = OAuthFixture::start().await;
    *fixture.model_response.lock().await = http_response(
        "403 Forbidden",
        "{\"code\":\"SecurityTokenExpired\",\"requestId\":\"req-1\"}",
    );
    let harness = harness(&fixture, true).await;
    let first = events(&harness.provider).await;
    assert!(
        matches!(first.as_slice(), [GenerateEvent::ProviderFailure(failure)] if failure.kind == ProviderFailureKind::CredentialsExpired),
        "{first:?}"
    );
    *fixture.model_response.lock().await =
        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\nevent: OK\ndata: {\"choices\":[{\"message\":{\"content\":\"next-answer\"}}]}\n\n".into();
    let second = events(&harness.provider).await;
    assert!(second
        .iter()
        .any(|event| matches!(event, GenerateEvent::TextDelta(text) if text == "next-answer")));
    let requests = fixture.requests.lock().await;
    assert_eq!(
        requests
            .iter()
            .filter(|request| request.contains("/cosh-oauth/credentials"))
            .count(),
        2
    );
    assert_eq!(
        requests
            .iter()
            .filter(|request| request.contains(super::API_PATH))
            .count(),
        2
    );
}

#[tokio::test]
async fn transport_failure_is_not_replayed() {
    let fixture = OAuthFixture::start().await;
    fixture.model_response.lock().await.clear();
    let harness = harness(&fixture, true).await;
    let events = events(&harness.provider).await;
    assert!(
        matches!(events.as_slice(), [GenerateEvent::ProviderFailure(failure)] if failure.kind == ProviderFailureKind::Transport && failure.dispatch == DispatchState::Unknown),
        "{events:?}"
    );
    let requests = fixture.requests.lock().await;
    assert_eq!(
        requests
            .iter()
            .filter(|request| request.contains(super::API_PATH))
            .count(),
        1
    );
}

#[tokio::test]
async fn from_oauth_rejects_untrusted_copilot_endpoints() {
    let dir = tempfile::tempdir().unwrap();
    let store = Arc::new(OAuthStore::new(
        dir.path(),
        Arc::new(MemoryBackend::default()),
    ));
    let client = Arc::new(super::oauth::client::OAuthClient::new(
        "https://sysom.cn-hangzhou.aliyuncs.com".into(),
    ));
    let manager = Arc::new(OAuthCredentialManager::new(client, store, 1));
    for base in ["https://evil.example", "http://127.0.0.1:8080", "not a url"] {
        assert!(
            SysomProvider::from_oauth(manager.clone(), base).is_err(),
            "{base}"
        );
    }
    let host = super::oauth::contract::bound_host();
    for base in [
        format!("https://{host}:8443"),
        format!("https://user@{host}"),
        format!("https://user:password@{host}"),
        format!("https://{host}/other-path"),
        format!("https://{host}?route=other"),
        format!("https://{host}#other"),
    ] {
        assert!(SysomProvider::from_oauth(manager.clone(), &base).is_err());
    }
    for base in [format!("https://{host}/"), format!("https://{host}:443/")] {
        assert!(SysomProvider::from_oauth(manager.clone(), &base).is_ok());
    }
    #[cfg(not(feature = "oauth-pre"))]
    assert!(SysomProvider::from_oauth(manager, "https://sysom.cn-hangzhou.aliyuncs.com").is_ok());
    #[cfg(feature = "oauth-pre")]
    {
        assert!(SysomProvider::from_oauth(
            manager.clone(),
            "https://sysom-pre.cn-hangzhou.aliyuncs.com"
        )
        .is_ok());
        assert!(
            SysomProvider::from_oauth(manager, "https://sysom.cn-hangzhou.aliyuncs.com").is_err()
        );
    }
}
