//! Keep request decoding errors local to their JSON-RPC frame.

use futures::{Sink, SinkExt, Stream, sink, stream};
use rmcp::model::{self, ConstString};
use rmcp::model::{ClientJsonRpcMessage, ErrorCode, RequestId, ServerJsonRpcMessage};
use serde_json::{Value, json};
use tokio::io::{self, AsyncBufReadExt, BufReader};
use tokio::sync::{mpsc, oneshot};

type Frame = (Value, oneshot::Sender<io::Result<()>>);

async fn send_frame(tx: &mpsc::Sender<Frame>, value: Value) -> io::Result<()> {
    let (done, flushed) = oneshot::channel();
    tx.send((value, done))
        .await
        .map_err(|_| io::ErrorKind::BrokenPipe)?;
    flushed.await.map_err(|_| io::ErrorKind::BrokenPipe)?
}

pub fn transport() -> (
    impl Sink<ServerJsonRpcMessage, Error = io::Error>,
    impl Stream<Item = ClientJsonRpcMessage>,
) {
    let (stdin, stdout) = rmcp::transport::stdio();
    // rmcp can stop polling input while it sends a normal response.
    // Only this task owns stdout, so either producer can finish a flush
    // even if the other producer is suspended. Each has one frame in flight.
    let (tx, mut rx) = mpsc::channel::<Frame>(2);
    tokio::spawn(async move {
        let mut writer = Box::pin(rmcp::transport::io::from_async_write(stdout));
        while let Some((value, done)) = rx.recv().await {
            let result = writer.send(value).await;
            let failed = result.is_err();
            let _ = done.send(result);
            if failed {
                break;
            }
        }
    });
    let output = sink::unfold(tx.clone(), |tx, msg: ServerJsonRpcMessage| async move {
        send_frame(&tx, serde_json::to_value(msg)?).await?;
        Ok(tx)
    });
    let input = stream::unfold((BufReader::new(stdin), tx), |(mut reader, tx)| async move {
        let mut line = Vec::new();
        loop {
            line.clear();
            match reader.read_until(b'\n', &mut line).await {
                Ok(0) => return None,
                Err(e) => {
                    tracing::warn!("MCP stdin failed: {e}");
                    return None;
                }
                Ok(_) => {}
            }
            if line.iter().all(u8::is_ascii_whitespace) {
                continue;
            }
            if let Ok(msg) = serde_json::from_slice(&line) {
                return Some((msg, (reader, tx)));
            }
            if let Some(reply) = error_reply(&line) {
                send_frame(&tx, reply).await.ok()?;
            }
        }
    });
    (output, input)
}

fn error_reply(line: &[u8]) -> Option<Value> {
    let (id, code, message) = match serde_json::from_slice::<Value>(line) {
        Err(_) => (Value::Null, ErrorCode::PARSE_ERROR, "Parse error"),
        Ok(v) => {
            // Never reply to notifications or responses.
            if v.get("result").is_some()
                || v.get("error").is_some()
                || (v["method"].is_string() && v.get("id").is_none())
            {
                return None;
            }
            let id = serde_json::from_value::<RequestId>(v["id"].clone()).ok();
            match (id, v["method"].as_str()) {
                (Some(id), Some(method)) if v["jsonrpc"] == "2.0" => {
                    // ClientRequest methods supported by rmcp 0.1.
                    match method {
                        model::InitializeResultMethod::VALUE
                        | model::PingRequestMethod::VALUE
                        | model::CompleteRequestMethod::VALUE
                        | model::SetLevelRequestMethod::VALUE
                        | model::GetPromptRequestMethod::VALUE
                        | model::ListPromptsRequestMethod::VALUE
                        | model::ListResourcesRequestMethod::VALUE
                        | model::ListResourceTemplatesRequestMethod::VALUE
                        | model::ReadResourceRequestMethod::VALUE
                        | model::SubscribeRequestMethod::VALUE
                        | model::UnsubscribeRequestMethod::VALUE
                        | model::CallToolRequestMethod::VALUE
                        | model::ListToolsRequestMethod::VALUE => {
                            (json!(id), ErrorCode::INVALID_PARAMS, "Invalid params")
                        }
                        _ => (json!(id), ErrorCode::METHOD_NOT_FOUND, "Method not found"),
                    }
                }
                (id, _) => (json!(id), ErrorCode::INVALID_REQUEST, "Invalid Request"),
            }
        }
    };
    Some(json!({"jsonrpc":"2.0","id":id,"error":{"code":code,"message":message}}))
}
