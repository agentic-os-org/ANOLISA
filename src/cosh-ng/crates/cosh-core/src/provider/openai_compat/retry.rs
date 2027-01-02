//! Retry policy for transient OpenAI-compatible failures.
//!
//! Only a request whose response carried an error status and no reply content
//! is retried. Because the stream is opened after a success status alone, a
//! retried request can never repeat output or a tool call the caller already
//! saw. Every wait is bounded, checks the cancel flag while sleeping, and is
//! skipped when it cannot finish before the task deadline.

use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use tokio::time::Instant;

/// Statuses that describe a temporary server condition, not a rejected request.
pub(super) const RETRYABLE_STATUSES: [u16; 4] = [429, 502, 503, 504];

/// Retries after the first attempt; the third failure is final.
pub(super) const MAX_RETRIES: usize = 2;

/// Upper bound on a server-provided `Retry-After`, so a misconfigured endpoint
/// cannot park a task for minutes per attempt.
pub(super) const RETRY_AFTER_CAP: Duration = Duration::from_secs(30);

/// Waits used when the response carries no usable `Retry-After`, indexed by retry.
pub(super) const RETRY_BACKOFF: [Duration; MAX_RETRIES] =
    [Duration::from_secs(1), Duration::from_secs(2)];

/// Longest a cancel may go unnoticed during a wait.
const CANCEL_POLL: Duration = Duration::from_millis(100);

/// Error codes that mark a 429 as an exhausted quota; waiting cannot help.
const QUOTA_EXHAUSTED_CODES: [&str; 2] = ["insufficient_quota", "QuotaExhausted"];

/// Wait before retrying a response of `status` whose body is `body`, or `None`
/// when the request must fail with its original error.
///
/// `retry_index` is 0 for the first retry. `retry_after` is the raw header
/// value; only the delay-seconds form is honoured, an HTTP-date falls back to
/// the short backoff. Only a 429 whose error-code field names an exhausted
/// quota is final; the same text in any other status or field is not.
pub(super) fn retry_delay(
    retry_index: usize,
    status: u16,
    retry_after: Option<&str>,
    body: &str,
) -> Option<Duration> {
    if retry_index >= MAX_RETRIES || !RETRYABLE_STATUSES.contains(&status) {
        return None;
    }
    if quota_exhausted(status, body) {
        return None;
    }
    Some(match retry_after.and_then(parse_retry_after) {
        Some(delay) => delay.min(RETRY_AFTER_CAP),
        None => RETRY_BACKOFF[retry_index],
    })
}

/// Whether a 429 body reports an exhausted quota through an error-code field.
///
/// Codes are matched exactly against the JSON `error.code` field and the
/// top-level `code`/`Code` fields some gateways use; free text such as a
/// human-readable message is not a code.
fn quota_exhausted(status: u16, body: &str) -> bool {
    if status != 429 {
        return false;
    }
    let Ok(value) = serde_json::from_str::<serde_json::Value>(body) else {
        return false;
    };
    let code = |value: &serde_json::Value, key: &str| {
        value
            .get(key)
            .and_then(serde_json::Value::as_str)
            .is_some_and(|code| QUOTA_EXHAUSTED_CODES.contains(&code))
    };
    code(&value, "code")
        || code(&value, "Code")
        || value.get("error").is_some_and(|e| code(e, "code"))
}

fn parse_retry_after(value: &str) -> Option<Duration> {
    value.trim().parse::<u64>().ok().map(Duration::from_secs)
}

/// Whether a wait of `delay` finishing now would still precede `deadline`.
/// Without a deadline every bounded wait fits.
pub(super) fn fits_before(deadline: Option<Instant>, delay: Duration) -> bool {
    deadline.is_none_or(|deadline| Instant::now() + delay <= deadline)
}

/// Sleep for `delay` unless `cancelled` is raised first.
///
/// Returns `true` when cancelled. The sleep is sliced so a cancel is noticed
/// within [`CANCEL_POLL`] rather than at the end of the full wait.
pub(super) async fn wait_or_cancel(delay: Duration, cancelled: &AtomicBool) -> bool {
    let wake = Instant::now() + delay;
    loop {
        if cancelled.load(Ordering::SeqCst) {
            return true;
        }
        let now = Instant::now();
        if now >= wake {
            return false;
        }
        tokio::time::sleep_until(wake.min(now + CANCEL_POLL)).await;
    }
}

#[cfg(test)]
library_tests! {
mod tests {
    use std::sync::Arc;

    use super::*;

    #[test]
    fn honours_delay_seconds_capped_at_thirty_seconds() {
        assert_eq!(
            retry_delay(0, 429, Some("1"), ""),
            Some(Duration::from_secs(1))
        );
        assert_eq!(
            retry_delay(0, 503, Some(" 2 "), ""),
            Some(Duration::from_secs(2))
        );
        assert_eq!(retry_delay(0, 429, Some("600"), ""), RETRY_AFTER_CAP.into());
        assert_eq!(retry_delay(1, 504, Some("0"), ""), Some(Duration::ZERO));
    }

    #[test]
    fn falls_back_to_short_backoff_without_usable_retry_after() {
        assert_eq!(retry_delay(0, 502, None, ""), Some(Duration::from_secs(1)));
        assert_eq!(retry_delay(1, 502, None, ""), Some(Duration::from_secs(2)));
        let http_date = "Wed, 21 Oct 2027 07:28:00 GMT";
        assert_eq!(
            retry_delay(0, 503, Some(http_date), ""),
            Some(Duration::from_secs(1))
        );
        assert_eq!(
            retry_delay(0, 503, Some("soon"), ""),
            Some(Duration::from_secs(1))
        );
    }

    #[test]
    fn gives_up_after_two_retries_or_on_a_final_status() {
        assert_eq!(retry_delay(MAX_RETRIES, 503, Some("1"), ""), None);
        for status in [400, 401, 403, 404, 500, 505] {
            assert_eq!(retry_delay(0, status, Some("1"), ""), None, "{status}");
        }
    }

    #[test]
    fn exhausted_quota_is_not_retried() {
        for body in [
            r#"{"error":{"code":"insufficient_quota"}}"#,
            r#"{"Code":"QuotaExhausted"}"#,
            r#"{"code":"insufficient_quota"}"#,
        ] {
            assert_eq!(retry_delay(0, 429, Some("1"), body), None, "{body}");
            assert_eq!(retry_delay(0, 429, None, body), None, "{body}");
        }
    }

    #[test]
    fn quota_codes_only_finalise_a_429_and_only_as_a_code_field() {
        let quota = r#"{"error":{"code":"insufficient_quota"}}"#;
        for status in [502, 503, 504] {
            assert_eq!(retry_delay(0, status, Some("1"), quota), Some(Duration::from_secs(1)));
        }
        for body in [
            r#"{"error":{"code":"rate_limit","message":"insufficient_quota: upgrade plan"}}"#,
            r#"{"error":{"message":"QuotaExhausted for this key"}}"#,
            "insufficient_quota",
        ] {
            assert_eq!(retry_delay(0, 429, Some("1"), body), Some(Duration::from_secs(1)), "{body}");
        }
    }

    #[test]
    fn wait_fits_only_before_the_deadline() {
        assert!(fits_before(None, RETRY_AFTER_CAP));
        let soon = Some(Instant::now() + Duration::from_millis(500));
        assert!(fits_before(soon, Duration::from_millis(100)));
        assert!(!fits_before(soon, Duration::from_secs(30)));
    }

    #[tokio::test]
    async fn wait_stops_early_once_cancelled() {
        let cancelled = Arc::new(AtomicBool::new(false));
        assert!(!wait_or_cancel(Duration::from_millis(30), &cancelled).await);

        tokio::spawn({
            let cancelled = Arc::clone(&cancelled);
            async move {
                tokio::time::sleep(Duration::from_millis(50)).await;
                cancelled.store(true, Ordering::SeqCst);
            }
        });
        let started = Instant::now();
        assert!(wait_or_cancel(Duration::from_secs(30), &cancelled).await);
        assert!(started.elapsed() < Duration::from_secs(1));
    }

    // ─── Attempts against a local server ───
    //
    // These drive the real `generate` request loop over TCP, one reply per
    // accepted connection, so the number of attempts is observed on the wire.

    use crate::provider::openai_compat::OpenAICompatProvider;
    use crate::provider::profile::GenericProfile;
    use crate::provider::{
        ContentGenerator, GenerateConfig, GenerateEvent, GenerateStream, Message, ProviderRetry,
        RetryContext, RetryNotifier,
    };
    use futures::StreamExt;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::{TcpListener, TcpStream};

    #[derive(Clone)]
    struct Reply {
        status: u16,
        reason: &'static str,
        /// Extra header lines, each ending in `\r\n`; may be empty.
        headers: &'static str,
        body: String,
    }

    fn rate_limited() -> Reply {
        Reply {
            status: 429,
            reason: "Too Many Requests",
            headers: "Retry-After: 1\r\n",
            body: r#"{"error":{"code":"rate_limit"}}"#.to_string(),
        }
    }

    fn overloaded(retry_after: &'static str) -> Reply {
        Reply {
            status: 503,
            reason: "Service Unavailable",
            headers: retry_after,
            body: "overloaded".to_string(),
        }
    }

    fn recovered() -> Reply {
        Reply {
            status: 200,
            reason: "OK",
            headers: "Content-Type: text/event-stream\r\n",
            body: concat!(
                "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"recovered\"}}]}\n\n",
                "data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n",
                "data: [DONE]\n\n"
            )
            .to_string(),
        }
    }

    /// Serve `replies` in order, one per connection, and report the request
    /// body bytes received for each.
    async fn serve(replies: Vec<Reply>) -> (String, Arc<std::sync::Mutex<Vec<String>>>) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let bodies = Arc::new(std::sync::Mutex::new(Vec::new()));
        let seen = Arc::clone(&bodies);
        tokio::spawn(async move {
            for reply in replies {
                let Ok((mut socket, _)) = listener.accept().await else {
                    break;
                };
                let request = read_request(&mut socket).await;
                seen.lock().unwrap().push(request);
                let response = format!(
                    "HTTP/1.1 {} {}\r\nContent-Type: application/json\r\n{}Content-Length: {}\r\n\
                     Connection: close\r\n\r\n{}",
                    reply.status,
                    reply.reason,
                    reply.headers,
                    reply.body.len(),
                    reply.body
                );
                let _ = socket.write_all(response.as_bytes()).await;
            }
        });
        (address.to_string(), bodies)
    }

    async fn read_request(socket: &mut TcpStream) -> String {
        let mut bytes = Vec::new();
        let mut chunk = [0; 4096];
        loop {
            let read = socket.read(&mut chunk).await.unwrap();
            assert_ne!(read, 0, "client closed before sending its request");
            bytes.extend_from_slice(&chunk[..read]);
            if let Some(end) = bytes.windows(4).position(|w| w == b"\r\n\r\n") {
                let head = String::from_utf8_lossy(&bytes[..end]).to_ascii_lowercase();
                let length = head
                    .lines()
                    .find_map(|line| line.strip_prefix("content-length:"))
                    .map_or(0, |value| value.trim().parse::<usize>().unwrap());
                if bytes.len() >= end + 4 + length {
                    return String::from_utf8_lossy(&bytes[end + 4..]).into_owned();
                }
            }
        }
    }

    type Waits = Arc<std::sync::Mutex<Vec<ProviderRetry>>>;

    fn recorder() -> (RetryNotifier, Waits) {
        let waits = Arc::new(std::sync::Mutex::new(Vec::new()));
        let notifier = RetryNotifier::new({
            let waits = Arc::clone(&waits);
            move |retry| {
                let waits = Arc::clone(&waits);
                Box::pin(async move {
                    waits.lock().unwrap().push(retry);
                })
            }
        });
        (notifier, waits)
    }

    fn provider_for(address: &str) -> OpenAICompatProvider {
        OpenAICompatProvider::new(
            &format!("http://{address}/v1"),
            "test",
            Box::new(GenericProfile),
            false,
        )
    }

    async fn collect(stream: GenerateStream) -> Vec<GenerateEvent> {
        let mut stream = stream;
        let mut events = Vec::new();
        while let Some(event) = stream.next().await {
            let terminal = matches!(
                event,
                GenerateEvent::MessageEnd | GenerateEvent::Error(_) | GenerateEvent::Cancelled
            );
            events.push(event);
            if terminal {
                break;
            }
        }
        events
    }

    fn text(events: &[GenerateEvent]) -> String {
        events
            .iter()
            .filter_map(|event| match event {
                GenerateEvent::TextDelta(text) => Some(text.as_str()),
                _ => None,
            })
            .collect()
    }

    fn context(notifier: Option<RetryNotifier>, deadline: Option<Instant>) -> RetryContext {
        RetryContext {
            deadline,
            retry_notifier: notifier,
        }
    }

    async fn generate(provider: &OpenAICompatProvider, retry: &RetryContext) -> String {
        provider
            .generate_with_retry(
                &[Message::user("PRIVATE-PROMPT")],
                &[],
                &GenerateConfig::default(),
                retry,
            )
            .await
            .err()
            .unwrap_or_default()
    }

    #[tokio::test]
    async fn generate_without_a_context_takes_the_default_retry_path() {
        let (address, bodies) = serve(vec![rate_limited(), recovered()]).await;
        let provider = provider_for(&address);

        let stream = provider
            .generate(
                &[Message::user("PRIVATE-PROMPT")],
                &[],
                &GenerateConfig::default(),
            )
            .await
            .unwrap();
        let events = collect(stream).await;

        assert_eq!(text(&events), "recovered");
        assert_eq!(bodies.lock().unwrap().len(), 2);
    }

    #[tokio::test]
    async fn retries_a_rate_limited_request_and_resends_the_same_body() {
        let (address, bodies) = serve(vec![rate_limited(), recovered()]).await;
        let (notifier, waits) = recorder();
        let provider = provider_for(&address);
        let retry = context(Some(notifier), None);

        let events = tokio::time::timeout(Duration::from_secs(5), async {
            let stream = provider
                .generate_with_retry(&[Message::user("PRIVATE-PROMPT")], &[], &GenerateConfig::default(), &retry)
                .await
                .unwrap();
            collect(stream).await
        })
        .await
        .expect("retry did not finish in time");

        assert_eq!(text(&events), "recovered");
        assert!(matches!(events.last(), Some(GenerateEvent::MessageEnd)));
        let bodies = bodies.lock().unwrap();
        assert_eq!(bodies.len(), 2);
        assert_eq!(
            bodies[0], bodies[1],
            "a retry must resend the original request"
        );
        assert!(bodies[0].contains("PRIVATE-PROMPT"));
        assert_eq!(
            *waits.lock().unwrap(),
            [ProviderRetry {
                attempt: 2,
                delay: Duration::from_secs(1)
            }]
        );
    }

    #[tokio::test]
    async fn fails_with_the_original_error_once_retries_are_exhausted() {
        let (address, bodies) = serve(vec![overloaded("Retry-After: 0\r\n"); 3]).await;
        let (notifier, waits) = recorder();
        let provider = provider_for(&address);

        let error = generate(
            &provider,
            &context(Some(notifier), None),
        )
        .await;

        assert_eq!(error, "API error 503 Service Unavailable: overloaded");
        assert_eq!(bodies.lock().unwrap().len(), 3);
        let waits = waits.lock().unwrap();
        assert_eq!(waits.len(), 2);
        assert_eq!((waits[0].attempt, waits[1].attempt), (2, 3));
        assert_eq!(waits[0].delay, Duration::ZERO);
    }

    #[tokio::test]
    async fn does_not_retry_an_exhausted_quota() {
        let (address, bodies) = serve(vec![Reply {
            status: 429,
            reason: "Too Many Requests",
            headers: "Retry-After: 1\r\n",
            body: r#"{"error":{"code":"insufficient_quota"}}"#.to_string(),
        }])
        .await;
        let (notifier, waits) = recorder();
        let provider = provider_for(&address);

        let error = generate(
            &provider,
            &context(Some(notifier), None),
        )
        .await;

        assert!(
            error.starts_with("API error 429 Too Many Requests: "),
            "{error}"
        );
        assert_eq!(bodies.lock().unwrap().len(), 1);
        assert!(waits.lock().unwrap().is_empty());
    }

    #[tokio::test]
    async fn does_not_retry_an_authentication_failure() {
        let (address, bodies) = serve(vec![Reply {
            status: 401,
            reason: "Unauthorized",
            headers: "",
            body: "invalid api key".to_string(),
        }])
        .await;

        let error = generate(&provider_for(&address), &RetryContext::default()).await;

        assert_eq!(error, "API error 401 Unauthorized: invalid api key");
        assert_eq!(bodies.lock().unwrap().len(), 1);
    }

    #[tokio::test]
    async fn fails_at_once_when_the_wait_would_pass_the_deadline() {
        let (address, bodies) = serve(vec![rate_limited(), recovered()]).await;
        let (notifier, waits) = recorder();
        let provider = provider_for(&address);
        let retry = context(Some(notifier), Some(Instant::now() + Duration::from_millis(500)));

        let started = Instant::now();
        let error = generate(&provider, &retry).await;

        assert!(
            error.starts_with("API error 429 Too Many Requests: "),
            "{error}"
        );
        assert!(started.elapsed() < Duration::from_millis(500));
        assert_eq!(bodies.lock().unwrap().len(), 1);
        assert!(waits.lock().unwrap().is_empty());
    }

    #[tokio::test]
    async fn stops_waiting_as_soon_as_cancelled() {
        let (address, bodies) = serve(vec![overloaded("Retry-After: 30\r\n"), recovered()]).await;
        let provider = Arc::new(provider_for(&address));
        let cancel = {
            let provider = Arc::clone(&provider);
            let bodies = Arc::clone(&bodies);
            tokio::spawn(async move {
                // `generate` resets the flag it checks, so cancel only once the
                // first attempt is on the wire.
                while bodies.lock().unwrap().is_empty() {
                    tokio::time::sleep(Duration::from_millis(10)).await;
                }
                provider.cancel();
            })
        };

        let started = Instant::now();
        let mut stream = tokio::time::timeout(
            Duration::from_secs(5),
            provider.generate_with_retry(&[Message::user("hello")], &[], &GenerateConfig::default(), &RetryContext::default()),
        )
        .await
        .expect("generate hung")
        .expect("a cancelled wait must not fail the request");
        cancel.await.unwrap();

        assert!(started.elapsed() < Duration::from_secs(1));
        assert!(matches!(
            stream.next().await,
            Some(GenerateEvent::Cancelled)
        ));
    }
}
}
