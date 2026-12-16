use super::*;
use crate::provider::sysom::oauth::contract::OAuthError;
use crate::provider::sysom::oauth::store::{OAuthSecretBackend, OAuthStore};
use std::sync::Arc;
use tokio::io::{AsyncWriteExt, BufReader};

struct MemoryBackend;
impl OAuthSecretBackend for MemoryBackend {
    fn set(&self, _: &str, _: &str) -> Result<(), OAuthError> {
        Ok(())
    }
    fn get(&self, _: &str) -> Result<Option<String>, OAuthError> {
        Ok(Some("fixture-refresh".into()))
    }
    fn delete(&self, _: &str) -> Result<(), OAuthError> {
        Ok(())
    }
}

#[tokio::test]
async fn oauth_completion_requires_a_committed_login_and_matching_request() {
    for (committed, confirmed, reported, mismatched_domain, omit_domain) in [
        (false, false, "1", true, false),
        (true, false, "1", false, false),
        (true, true, "2", false, false),
        (true, true, "1", true, false),
        (true, true, "1", false, true),
        (true, true, "1", false, false),
    ] {
        let directory = tempfile::tempdir().unwrap();
        let backend = Arc::new(MemoryBackend);
        let store = OAuthStore::new(directory.path(), backend.clone());
        let mut reported_domain = "a".repeat(64);
        if committed {
            let client_id = crate::provider::sysom::oauth::contract::expected_client_id()
                .unwrap_or("fixture-app");
            let (login, _) = store
                .commit_login(
                    &store.read_state().unwrap(),
                    client_id,
                    "fixture-refresh",
                    None,
                )
                .unwrap();
            if confirmed {
                let path = directory
                    .path()
                    .join(crate::provider::sysom::oauth::contract::state_file_name());
                let mut state: serde_json::Value =
                    serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
                state["confirmed_account"] =
                    serde_json::json!({"client_id":client_id,"account_id":"101123456"});
                std::fs::write(path, serde_json::to_vec(&state).unwrap()).unwrap();
            }
            if !mismatched_domain {
                reported_domain = store.history_domain(&login.client_id, &login.slot).unwrap();
            }
        }
        let (output, mut receiver) = tokio::io::duplex(8192);
        let (mut sender, input) = tokio::io::duplex(8192);
        let mut writer = CapturingWriter(output);
        let mut lines = BufReader::new(input).lines();
        let mut buffered = Vec::new();
        let reply = async {
            let mut events = BufReader::new(&mut receiver).lines();
            let event: serde_json::Value =
                serde_json::from_str(&events.next_line().await.unwrap().unwrap()).unwrap();
            assert_eq!(
                event["request"]["providers"][0]["id"],
                "aliyun_oauth_browser"
            );
            assert_eq!(event["request"]["providers"].as_array().unwrap().len(), 2);
            let mut values = serde_json::json!({"oauth_generation":reported});
            if !omit_domain {
                values["oauth_domain"] = serde_json::json!(reported_domain);
            }
            let response = serde_json::json!({"type":"control_response","response":{"subtype":"success","request_id":event["request_id"],"response":{"provider_id":"aliyun_oauth","values":values,"persist":false}}});
            assert!(
                serde_json::from_value::<crate::protocol::InputMessage>(response.clone()).is_ok()
            );
            sender
                .write_all(format!("{response}\n").as_bytes())
                .await
                .unwrap();
        };
        crate::auth::oauth::TEST_CONFIG_DIR
            .scope(
                directory.path().to_path_buf(),
                crate::auth::oauth::TEST_BACKEND.scope(backend, async {
                    let mut config = CoreConfig::default();
                    let (authenticated, ()) =
                        tokio::time::timeout(std::time::Duration::from_secs(3), async {
                            tokio::join!(
                                request_oauth(&mut config, &mut lines, &mut writer, &mut buffered),
                                reply
                            )
                        })
                        .await
                        .expect("local auth exchange must complete");
                    assert_eq!(
                        authenticated.is_some(),
                        confirmed && reported == "1" && !mismatched_domain && !omit_domain
                    );
                    assert!(buffered.is_empty());
                }),
            )
            .await;
    }
}

pub(crate) struct CapturingWriter(pub(crate) tokio::io::DuplexStream);
impl Write for CapturingWriter {
    fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
        use std::pin::Pin;
        use std::task::{Context, Poll};
        use tokio::io::AsyncWrite;
        let mut context = Context::from_waker(futures::task::noop_waker_ref());
        match Pin::new(&mut self.0).poll_write(&mut context, bytes) {
            Poll::Ready(result) => result,
            Poll::Pending => Err(std::io::ErrorKind::WouldBlock.into()),
        }
    }
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

#[tokio::test]
async fn oauth_wait_shutdown_does_not_admit_or_lose_shutdown() {
    let mut lines = BufReader::new(&b"{\"type\":\"control_request\",\"request_id\":\"stop\",\"request\":{\"subtype\":\"shutdown\"}}\n"[..]).lines();
    let mut output = Vec::new();
    let mut buffered = Vec::new();
    assert!(request_oauth(
        &mut CoreConfig::default(),
        &mut lines,
        &mut output,
        &mut buffered
    )
    .await
    .is_none());
    assert_eq!(buffered.len(), 1);
    assert!(buffered[0].contains("shutdown"));
}

#[tokio::test]
async fn oauth_wait_interrupt_cancels_without_waiting_for_input_close() {
    let (mut sender, input) = tokio::io::duplex(1024);
    sender
        .write_all(b"{\"type\":\"control_request\",\"request_id\":\"cancel\",\"request\":{\"subtype\":\"interrupt\"}}\n")
        .await
        .unwrap();
    let mut lines = BufReader::new(input).lines();
    let mut output = Vec::new();
    let mut buffered = Vec::new();
    let authenticated = tokio::time::timeout(
        std::time::Duration::from_millis(100),
        request_oauth(
            &mut CoreConfig::default(),
            &mut lines,
            &mut output,
            &mut buffered,
        ),
    )
    .await
    .expect("interrupt must finish while input remains open");
    assert!(authenticated.is_none());
    assert!(buffered.is_empty());
    drop(sender);
}

#[tokio::test]
async fn incompatible_initialize_stops_oauth_wait_before_valid_completion() {
    let directory = tempfile::tempdir().unwrap();
    let backend = Arc::new(MemoryBackend);
    let store = OAuthStore::new(directory.path(), backend.clone());
    let client_id =
        crate::provider::sysom::oauth::contract::expected_client_id().unwrap_or("fixture-app");
    let (login, _) = store
        .commit_login(
            &store.read_state().unwrap(),
            client_id,
            "fixture-refresh",
            None,
        )
        .unwrap();
    let domain = store.history_domain(&login.client_id, &login.slot).unwrap();
    let (output, mut receiver) = tokio::io::duplex(8192);
    let (mut sender, input) = tokio::io::duplex(8192);
    let mut writer = CapturingWriter(output);
    let mut lines = BufReader::new(input).lines();
    let mut buffered = Vec::new();
    let init = r#"{"type":"control_request","request_id":"bad-init","request":{"subtype":"initialize","protocol_version":999}}"#;
    let reply = async {
        let mut events = BufReader::new(&mut receiver).lines();
        let event: serde_json::Value =
            serde_json::from_str(&events.next_line().await.unwrap().unwrap()).unwrap();
        let completion = serde_json::json!({"type":"control_response","response":{"subtype":"success","request_id":event["request_id"],"response":{"provider_id":"aliyun_oauth","values":{"oauth_generation":"1","oauth_domain":domain},"persist":false}}});
        sender
            .write_all(format!("{init}\n{completion}\n").as_bytes())
            .await
            .unwrap();
        completion.to_string()
    };
    crate::auth::oauth::TEST_CONFIG_DIR
        .scope(
            directory.path().to_path_buf(),
            crate::auth::oauth::TEST_BACKEND.scope(backend, async {
                let mut config = CoreConfig::default();
                let (authenticated, completion) =
                    tokio::time::timeout(std::time::Duration::from_secs(3), async {
                        tokio::join!(
                            request_oauth(&mut config, &mut lines, &mut writer, &mut buffered),
                            reply
                        )
                    })
                    .await
                    .unwrap();
                assert!(
                    authenticated.is_none(),
                    "incompatible protocol must not admit the original question"
                );
                assert_eq!(buffered, vec![init.to_owned()]);
                assert_eq!(lines.next_line().await.unwrap(), Some(completion));
                assert_eq!(store.read_state().unwrap().active.unwrap().generation, 1);
            }),
        )
        .await;
}

#[tokio::test]
async fn first_use_other_model_reuses_validated_auth_without_oauth() {
    use tokio::io::AsyncReadExt;
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let base = format!("http://{}/v1", listener.local_addr().unwrap());
    let server = tokio::spawn(async move {
        let (mut socket, _) = listener.accept().await.unwrap();
        let mut request = [0u8; 4096];
        let received = socket.read(&mut request).await.unwrap();
        assert!(received > 0);
        let body = r#"{"id":"fixture-model","object":"model"}"#;
        socket.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).as_bytes()).await.unwrap();
    });
    let (output, receiver) = tokio::io::duplex(16384);
    let (mut sender, input) = tokio::io::duplex(16384);
    let mut writer = CapturingWriter(output);
    let mut lines = BufReader::new(input).lines();
    let mut events = BufReader::new(receiver).lines();
    let mut config = CoreConfig::default();
    let mut buffered = Vec::new();
    let reply = async {
        let first: serde_json::Value =
            serde_json::from_str(&events.next_line().await.unwrap().unwrap()).unwrap();
        let choice = serde_json::json!({"type":"control_response","response":{"subtype":"success","request_id":first["request_id"],"response":{"provider_id":"cosh_configure_model","persist":false}}});
        assert!(serde_json::from_value::<crate::protocol::InputMessage>(choice.clone()).is_ok());
        sender
            .write_all(format!("{choice}\n").as_bytes())
            .await
            .unwrap();
        let second: serde_json::Value =
            serde_json::from_str(&events.next_line().await.unwrap().unwrap()).unwrap();
        assert_eq!(second["request"]["subtype"], "auth_required");
        assert!(second["request"]["providers"]
            .as_array()
            .unwrap()
            .iter()
            .any(|provider| provider["id"] == "openai_compat"));
        let credentials = serde_json::json!({"type":"control_response","response":{"subtype":"success","request_id":second["request_id"],"response":{"provider_id":"fixture","provider_type":"openai_compat","values":{"base_url":base,"api_key":"synthetic-key","model":"fixture-model"},"persist":false}}});
        sender
            .write_all(format!("{credentials}\n").as_bytes())
            .await
            .unwrap();
        let next = events.next_line().await.unwrap().unwrap();
        let next: serde_json::Value = serde_json::from_str(&next).unwrap();
        assert_eq!(next["status"], "auth_ok");
    };
    let (configured, ()) = tokio::time::timeout(std::time::Duration::from_secs(4), async {
        tokio::join!(
            request_oauth(&mut config, &mut lines, &mut writer, &mut buffered),
            reply
        )
    })
    .await
    .expect("local configure flow must complete");
    assert!(matches!(configured, Some(FirstUseAuth::Configured)));
    assert_eq!(config.ai.active_provider.as_deref(), Some("fixture"));
    assert_eq!(config.resolve_provider().model, "fixture-model");
    assert!(buffered.is_empty());
    server.await.unwrap();
}
