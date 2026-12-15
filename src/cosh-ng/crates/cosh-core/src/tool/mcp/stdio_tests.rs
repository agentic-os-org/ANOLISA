//! Stdio framing must survive cancellation without resetting its message limit.

use super::*;

const STARTUP: &str = r#"
while IFS= read -r request; do
  case "$request" in
    *'"method":"initialize"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25","capabilities":{"tools":{}}}}'
      ;;
    *'"method":"tools/list"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"probe","inputSchema":{"type":"object"}}]}}'
      ;;
    *'"method":"tools/call"'*) break ;;
  esac
done
"#;

async fn connect_server(body: &str) -> (tempfile::TempDir, McpClient) {
    let directory = tempfile::tempdir().unwrap();
    let script = directory.path().join("stdio-server.sh");
    std::fs::write(&script, format!("{STARTUP}\n{body}")).unwrap();
    let config = serde_json::from_value::<McpServerConfig>(json!({
        "command": "sh",
        "args": [script],
        "startup_timeout_ms": 5_000,
        "timeout_ms": 1_000
    }))
    .unwrap();
    let (client, tools) = McpClient::connect("framing", &config, directory.path())
        .await
        .unwrap();
    assert_eq!(tools.len(), 1);
    assert_eq!(tools[0].name, "probe");
    (directory, client)
}

#[tokio::test]
async fn request_timeout_preserves_partial_stdio_response() {
    for (scenario, prefix, suffix) in [
        (
            "ASCII split",
            r#"printf '%s' '{"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"old'"#,
            r#"printf '%s\n' ' response"}]}}'"#,
        ),
        (
            "UTF-8 split",
            r#"printf '{"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"\344'"#,
            r#"printf '\270\255"}]}}\n'"#,
        ),
    ] {
        let body = format!(
            r#"
{prefix}
# Only the next request releases the remainder: no server-side timing race.
IFS= read -r next_request || exit 1
{suffix}
printf '%s\n' '{{"jsonrpc":"2.0","id":4,"result":{{"content":[{{"type":"text","text":"second response"}}]}}}}'
"#
        );
        let (_directory, client) = connect_server(&body).await;

        let error = client.call_tool("probe", json!({})).await.unwrap_err();
        assert!(error.contains("timed out"), "{scenario}: {error}");

        let result = client
            .call_tool("probe", json!({}))
            .await
            .unwrap_or_else(|error| panic!("{scenario}: {error}"));
        assert_eq!(
            result["content"][0]["text"], "second response",
            "{scenario}"
        );
    }
}

#[tokio::test]
async fn repeated_request_timeouts_preserve_one_stdio_message() {
    let (_directory, client) = connect_server(
        r#"
printf '%s' '{"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"first'
IFS= read -r next_request || exit 1
printf '%s' ' second'
IFS= read -r next_request || exit 1
printf '%s\n' ' third"}]}}'
printf '%s\n' '{"jsonrpc":"2.0","id":4,"result":{"content":[{"type":"text","text":"stale second response"}]}}'
printf '%s\n' '{"jsonrpc":"2.0","id":5,"result":{"content":[{"type":"text","text":"third response"}]}}'
"#,
    )
    .await;

    for attempt in 1..=2 {
        let error = client.call_tool("probe", json!({})).await.unwrap_err();
        assert!(error.contains("timed out"), "attempt {attempt}: {error}");
    }

    let result = client.call_tool("probe", json!({})).await.unwrap();
    assert_eq!(result["content"][0]["text"], "third response");
}

#[tokio::test]
async fn resumed_stdio_message_keeps_the_total_size_limit() {
    let (_directory, client) = connect_server(
        r#"
printf '%s' '{"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"'
head -c 600000 /dev/zero | tr '\0' x
IFS= read -r next_request || exit 1
head -c 600000 /dev/zero | tr '\0' x
printf '%s\n' '"}]}}'
printf '%s\n' '{"jsonrpc":"2.0","id":4,"result":{"content":[{"type":"text","text":"second response"}]}}'
IFS= read -r third_request || exit 1
printf '%s\n' '{"jsonrpc":"2.0","id":5,"result":{"value":5}}'
"#,
    )
    .await;

    let error = client.call_tool("probe", json!({})).await.unwrap_err();
    assert!(error.contains("timed out"), "{error}");

    let error = client.call_tool("probe", json!({})).await.unwrap_err();
    assert!(
        error.contains("MCP message exceeds maximum size of 1048576 bytes"),
        "{error}"
    );

    // The second call exposed the late overflow. Its queued response must
    // still be matched by ID after discarding the rest of the first line.
    let result = client.call_tool("probe", json!({})).await.unwrap();
    assert_eq!(result["value"], 5);
}

#[tokio::test]
async fn stdio_enforces_wire_size_and_invalid_response_boundaries() {
    let prefix = r#"{"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":""#;
    let suffix = "\"}]}}";
    for wire_bytes in [MAX_MCP_MESSAGE_BYTES, MAX_MCP_MESSAGE_BYTES + 1] {
        let padding = wire_bytes - prefix.len() - suffix.len() - 1;
        let body = format!(
            r#"
printf '%s' '{prefix}'
head -c {padding} /dev/zero | tr '\0' x
printf '%s\n' '{suffix}'
"#
        );
        let (_directory, client) = connect_server(&body).await;
        let result = client.call_tool("probe", json!({})).await;

        if wire_bytes == MAX_MCP_MESSAGE_BYTES {
            let result = result.unwrap();
            let text = result["content"][0]["text"].as_str().unwrap();
            assert_eq!(text.len(), padding);
            assert!(text.bytes().all(|byte| byte == b'x'));
        } else {
            let error = result.unwrap_err();
            assert!(
                error.contains("MCP message exceeds maximum size"),
                "{error}"
            );
        }
    }

    for (body, expected_error) in [
        (":", "MCP server closed stdout before responding"),
        (
            r#"printf '%s\n' '{invalid JSON}'"#,
            "MCP server emitted invalid JSON-RPC",
        ),
    ] {
        let (_directory, client) = connect_server(body).await;
        let error = client.call_tool("probe", json!({})).await.unwrap_err();
        assert!(error.contains(expected_error), "{error}");
    }
}

#[tokio::test]
async fn stdio_preserves_crlf_and_unterminated_eof_responses() {
    for ending in ["\\r\\n", ""] {
        let body = format!(
            r#"printf '%s{ending}' '{{"jsonrpc":"2.0","id":3,"result":{{"content":[{{"type":"text","text":"complete response"}}]}}}}'"#
        );
        let (_directory, client) = connect_server(&body).await;

        let result = client.call_tool("probe", json!({})).await.unwrap();
        assert_eq!(result["content"][0]["text"], "complete response");
    }
}

#[tokio::test]
async fn oversized_stdio_response_does_not_poison_later_requests() {
    for extra in [1, 32_768] {
        let body = format!(
            r#"
head -c {payload} /dev/zero | tr '\0' x
printf '\n'
for id in 4 5; do
  IFS= read -r request || exit 1
  printf '{{"jsonrpc":"2.0","id":%s,"result":{{"value":%s}}}}\n' "$id" "$id"
done
"#,
            payload = MAX_MCP_MESSAGE_BYTES + extra - 1
        );
        let (_directory, client) = connect_server(&body).await;
        let error = client.call_tool("probe", json!({})).await.unwrap_err();
        assert!(error.contains("exceeds maximum size"), "{error}");
        for id in [4, 5] {
            let result = client.call_tool("probe", json!({})).await.unwrap();
            assert_eq!(result["value"], id);
        }
    }
}

#[tokio::test]
async fn unfinished_oversized_stdio_response_blocks_new_writes() {
    let (directory, client) = connect_server(
        r#"
head -c 1048577 /dev/zero | tr '\0' x
if IFS= read -r request; then
  printf '%s\n' "$request" > unexpected-request
fi
"#,
    )
    .await;

    let error = client.call_tool("probe", json!({})).await.unwrap_err();
    assert!(error.contains("exceeds maximum size"), "{error}");
    for _ in 0..2 {
        let error = client.call_tool("probe", json!({})).await.unwrap_err();
        assert!(error.contains("timed out"), "{error}");
        assert!(!directory.path().join("unexpected-request").exists());
    }
}
