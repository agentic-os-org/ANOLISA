//! Exercise prepare-shell against a daemon that can decline to acknowledge a denial receipt.

use std::process::{Command, Stdio};
use std::time::Duration;

use asc_daemon_protocol::{DaemonRequest, OsAuthorizationRequest, method};
use serde_json::json;
use tokio::io::{AsyncBufReadExt as _, AsyncWriteExt as _, BufReader};
use tokio::net::UnixListener;

#[tokio::test]
#[ignore = "requires a root-owned daemon socket; exercised by test-sandbox-cli-coverage"]
async fn blocked_shell_reports_unconfirmed_receipt_and_never_returns_a_launcher() {
    assert!(rustix::process::geteuid().is_root());
    let work = tempfile::tempdir().unwrap();
    let socket = work.path().join("daemon.sock");
    let listener = UnixListener::bind(&socket).unwrap();
    let input = json!({
        "cwd": work.path(), "command": "touch target", "agent_type": "pi",
        "invocation_id": "a".repeat(64)
    });
    for (recorded, exit) in [(true, 1), (false, 74)] {
        let mut child = Command::new(env!("CARGO_BIN_EXE_agent-sec-cli"))
            .arg("--socket")
            .arg(&socket)
            .args(["--timeout-ms", "4000", "sandbox", "prepare-shell"])
            .current_dir(work.path())
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        serde_json::to_writer(child.stdin.take().unwrap(), &input).unwrap();
        let exchange = async {
            for expected in [
                method::INTENT_PROPOSE_COMMAND,
                method::AUTHORIZATION_EVALUATE,
                method::AUTHORIZATION_REPORT,
            ] {
                let (mut stream, _) = listener.accept().await.unwrap();
                let mut line = String::new();
                BufReader::new(&mut stream)
                    .read_line(&mut line)
                    .await
                    .unwrap();
                let request: DaemonRequest = serde_json::from_str(&line).unwrap();
                assert_eq!(request.method, expected);
                let result = match expected {
                    method::INTENT_PROPOSE_COMMAND => json!({"outcome":"candidate", "policy":""}),
                    method::AUTHORIZATION_EVALUATE => {
                        let auth: OsAuthorizationRequest =
                            serde_json::from_value(request.params).unwrap();
                        json!({
                            "decision_id":"denied", "execution_id":auth.context.execution_id,
                            "request_id":auth.request_id, "request_digest":auth.digest().unwrap(),
                            "principal":auth.context.agent, "launch":auth.context.launch,
                            "verdict":"DENY", "reason":"fixture", "warnings":[],
                            "policy_version":"fixture", "expires_at":chrono::Utc::now().timestamp() + 60
                        })
                    }
                    method::AUTHORIZATION_REPORT => {
                        assert_eq!(request.params["result"]["started"], false);
                        json!({"decision_id":"denied", "recorded":recorded})
                    }
                    _ => unreachable!(),
                };
                let reply = json!({"requestId":"fixture", "result":result});
                stream
                    .write_all(format!("{reply}\n").as_bytes())
                    .await
                    .unwrap();
            }
        };
        let exchange = tokio::time::timeout(Duration::from_secs(6), exchange).await;
        let output = child.wait_with_output().unwrap();
        let stderr = String::from_utf8(output.stderr).unwrap();
        assert!(exchange.is_ok(), "incomplete exchange: {stderr}");
        assert_eq!(output.status.code(), Some(exit), "{stderr}");
        assert!(stderr.contains("Deny"), "{stderr}");
        assert_eq!(
            stderr.contains("invalid receipt acknowledgement"),
            !recorded,
            "{stderr}"
        );
        assert!(output.stdout.is_empty());
        assert!(!work.path().join("target").exists());
    }
}
