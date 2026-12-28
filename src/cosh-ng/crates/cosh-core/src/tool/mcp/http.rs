//! Streamable HTTP transport for configured MCP servers.

use std::pin::Pin;

use futures::{Stream, StreamExt};
use reqwest::header::{ACCEPT, CONTENT_TYPE};
use serde_json::{json, Value};

use super::{
    expand_env_vars, oauth, roots_response, validate_http_endpoint, MAX_MCP_MESSAGE_BYTES,
};

pub(super) const SESSION_EXPIRED_ERROR: &str = "MCP HTTP session expired";
pub(super) const SESSION_EXPIRED_DURING_STREAM_ERROR: &str =
    "MCP HTTP session expired while resuming SSE response";
pub(super) const LEGACY_FALLBACK_ERROR: &str = "MCP server requires legacy HTTP+SSE transport";
const MAX_SSE_RESUME_ATTEMPTS: usize = 5;
const MAX_SSE_RETRY_DELAY: std::time::Duration = std::time::Duration::from_secs(30);

/// Stateful HTTP connection that carries the MCP session between requests.
pub(super) struct HttpConnection {
    client: reqwest::Client,
    endpoint: reqwest::Url,
    server_name: String,
    bearer_token: Option<String>,
    oauth_credentials: Option<oauth::OAuthCredentials>,
    session_id: Option<String>,
    initialized: bool,
    next_request_id: u64,
    workspace_root: std::path::PathBuf,
}

impl HttpConnection {
    /// Creates a connection without sending traffic until MCP initialization.
    pub(super) async fn new(
        server_name: &str,
        endpoint: &str,
        bearer_token: Option<&str>,
        oauth_resource: Option<&str>,
        workspace_root: std::path::PathBuf,
    ) -> Result<Self, String> {
        let endpoint = validate_http_endpoint(&expand_env_vars(endpoint))?;
        let oauth_resource = oauth_resource.map(expand_env_vars);
        let client = reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .build()
            .map_err(|error| format!("failed to build MCP HTTP client: {error}"))?;
        let oauth_credentials = if bearer_token.is_none() {
            oauth::load_credentials(server_name, &endpoint, oauth_resource.as_deref()).await?
        } else {
            None
        };

        Ok(Self {
            client,
            endpoint,
            server_name: server_name.to_string(),
            bearer_token: bearer_token.map(expand_env_vars),
            oauth_credentials,
            session_id: None,
            initialized: false,
            next_request_id: 1,
            workspace_root,
        })
    }

    /// Sends one JSON-RPC request and returns its matching MCP result.
    pub(super) async fn request(
        &mut self,
        protocol_version: &str,
        method: &str,
        params: Value,
    ) -> Result<Value, String> {
        let id = self.next_request_id;
        self.next_request_id += 1;
        let message = json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": method,
            "params": params,
        });
        let response = self.post(protocol_version, method, message).await?;
        let result = self
            .read_response(response, protocol_version, id, method)
            .await?;
        if method == "initialize" {
            self.initialized = true;
        }
        Ok(result)
    }

    /// Sends an MCP notification and verifies that the server accepted it.
    pub(super) async fn notify(
        &mut self,
        protocol_version: &str,
        method: &str,
        params: Value,
    ) -> Result<(), String> {
        let message = json!({
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        });
        let response = self.post(protocol_version, method, message).await?;
        if !response.status().is_success() {
            return Err(format!(
                "MCP HTTP notification '{method}' failed with status {}",
                response.status()
            ));
        }
        Ok(())
    }

    async fn post(
        &mut self,
        protocol_version: &str,
        method: &str,
        message: Value,
    ) -> Result<reqwest::Response, String> {
        let mut response = self.send(protocol_version, message.clone()).await?;
        if response.status() == reqwest::StatusCode::UNAUTHORIZED && self.bearer_token.is_none() {
            if let Some(credentials) = self.oauth_credentials.as_mut() {
                oauth::refresh_credentials(&self.server_name, credentials, true).await?;
                response = self.send(protocol_version, message).await?;
            }
        }
        if response.status() == reqwest::StatusCode::NOT_FOUND && self.session_id.is_some() {
            self.session_id = None;
            self.initialized = false;
            return Err(SESSION_EXPIRED_ERROR.to_string());
        }
        if method == "initialize"
            && matches!(
                response.status(),
                reqwest::StatusCode::BAD_REQUEST
                    | reqwest::StatusCode::NOT_FOUND
                    | reqwest::StatusCode::METHOD_NOT_ALLOWED
            )
        {
            return Err(LEGACY_FALLBACK_ERROR.to_string());
        }
        if !response.status().is_success() {
            if response.status() == reqwest::StatusCode::FORBIDDEN
                && self.bearer_token.is_none()
                && self.oauth_credentials.is_some()
            {
                let scope_hint = oauth::challenged_scopes(response.headers())
                    .filter(|scopes| !scopes.is_empty())
                    .map(|scopes| format!(" for scopes {}", scopes.join(" ")))
                    .unwrap_or_default();
                return Err(format!(
                    "MCP HTTP request '{method}' requires additional OAuth authorization{scope_hint}; run 'cosh-core mcp login {}'",
                    self.server_name
                ));
            }
            let login_hint = if response.status() == reqwest::StatusCode::UNAUTHORIZED
                && self.bearer_token.is_none()
                && self.oauth_credentials.is_none()
            {
                format!("; run 'cosh-core mcp login {}'", self.server_name)
            } else {
                String::new()
            };
            return Err(format!(
                "MCP HTTP request '{method}' failed with status {}{login_hint}",
                response.status()
            ));
        }
        if let Some(session_id) = response
            .headers()
            .get("MCP-Session-Id")
            .and_then(|value| value.to_str().ok())
        {
            self.session_id = Some(session_id.to_string());
        }
        Ok(response)
    }

    async fn send(
        &mut self,
        protocol_version: &str,
        message: Value,
    ) -> Result<reqwest::Response, String> {
        if let Some(credentials) = self.oauth_credentials.as_mut() {
            oauth::refresh_credentials(&self.server_name, credentials, false).await?;
        }
        let mut request = self
            .client
            .post(self.endpoint.clone())
            .header(ACCEPT, "application/json, text/event-stream")
            .header(CONTENT_TYPE, "application/json")
            .json(&message);
        if self.initialized {
            request = request.header("MCP-Protocol-Version", protocol_version);
        }
        if let Some(session_id) = &self.session_id {
            request = request.header("MCP-Session-Id", session_id);
        }
        if let Some(token) = &self.bearer_token {
            request = request.bearer_auth(token);
        } else if let Some(credentials) = &self.oauth_credentials {
            request = request.bearer_auth(&credentials.access_token);
        }
        request
            .send()
            .await
            .map_err(|error| format!("MCP HTTP request failed: {error}"))
    }

    async fn read_response(
        &mut self,
        response: reqwest::Response,
        protocol_version: &str,
        id: u64,
        method: &str,
    ) -> Result<Value, String> {
        let content_type = response
            .headers()
            .get(CONTENT_TYPE)
            .and_then(|value| value.to_str().ok())
            .unwrap_or_default()
            .to_ascii_lowercase();
        if content_type.starts_with("text/event-stream") {
            return self
                .read_sse_response(response, protocol_version, id, method)
                .await;
        }
        if !content_type.starts_with("application/json") {
            return Err(format!(
                "MCP HTTP response to '{method}' has unsupported content type '{content_type}'"
            ));
        }

        let bytes = read_limited_body(response).await?;
        let message: Value = serde_json::from_slice(&bytes)
            .map_err(|error| format!("MCP HTTP response to '{method}' is invalid JSON: {error}"))?;
        extract_result(message, id, method)
    }

    /// Closes an HTTP session after a short-lived management command.
    pub(super) async fn close(&mut self, protocol_version: &str) -> Result<(), String> {
        let Some(session_id) = self.session_id.take() else {
            return Ok(());
        };
        let mut refreshed = false;
        if let Some(credentials) = self
            .oauth_credentials
            .as_mut()
            .filter(|credentials| credentials.is_expired())
        {
            oauth::refresh_credentials(&self.server_name, credentials, true).await?;
            refreshed = true;
        }
        let mut response = self.delete_session(&session_id, protocol_version).await?;
        if !refreshed && response.status() == reqwest::StatusCode::UNAUTHORIZED {
            if let Some(credentials) = self.oauth_credentials.as_mut() {
                oauth::refresh_credentials(&self.server_name, credentials, true).await?;
                response = self.delete_session(&session_id, protocol_version).await?;
            }
        }
        if response.status().is_success()
            || response.status() == reqwest::StatusCode::METHOD_NOT_ALLOWED
        {
            return Ok(());
        }
        Err(format!(
            "failed to close MCP HTTP session: server returned {}",
            response.status()
        ))
    }

    async fn delete_session(
        &self,
        session_id: &str,
        protocol_version: &str,
    ) -> Result<reqwest::Response, String> {
        let mut request = self
            .client
            .delete(self.endpoint.clone())
            .header("MCP-Session-Id", session_id);
        if self.initialized {
            request = request.header("MCP-Protocol-Version", protocol_version);
        }
        if let Some(token) = &self.bearer_token {
            request = request.bearer_auth(token);
        } else if let Some(credentials) = &self.oauth_credentials {
            request = request.bearer_auth(&credentials.access_token);
        }
        request
            .send()
            .await
            .map_err(|error| format!("failed to close MCP HTTP session: {error}"))
    }

    async fn read_sse_response(
        &mut self,
        response: reqwest::Response,
        protocol_version: &str,
        id: u64,
        method: &str,
    ) -> Result<Value, String> {
        let mut response = response;
        let mut last_event_id = None;
        let mut retry_delay = None;
        let mut resume_attempts = 0usize;

        loop {
            let mut stream = response.bytes_stream();
            let mut line_buffer = SseLineBuffer::default();
            let mut event_data = SseDataBuffer::default();
            let mut event_name: Option<String> = None;
            let mut event_id: Option<String> = None;

            while let Some(chunk) = stream.next().await {
                let chunk =
                    chunk.map_err(|error| format!("failed to read MCP SSE response: {error}"))?;
                line_buffer.push_chunk(&chunk, "MCP SSE response")?;

                while let Some(event_line) = line_buffer.next_line() {
                    if event_line.is_empty() {
                        if let Some(event_id) = event_id.take() {
                            last_event_id = (!event_id.is_empty()).then_some(event_id);
                        }
                        let dispatched_event = event_name.take();
                        let Some(data) = event_data.take() else {
                            continue;
                        };
                        if !matches!(
                            dispatched_event.as_deref(),
                            None | Some("") | Some("message")
                        ) || data.is_empty()
                        {
                            continue;
                        }
                        let message: Value = serde_json::from_str(&data).map_err(|error| {
                            format!("MCP SSE response to '{method}' is invalid JSON: {error}")
                        })?;
                        // Each direction has its own request IDs, so a server
                        // request can share the ID of the awaited response.
                        if message.get("method").is_some() && message.get("id").is_some() {
                            self.respond_to_server_request(protocol_version, message)
                                .await?;
                            continue;
                        }
                        if message.get("id").and_then(Value::as_u64) == Some(id) {
                            return extract_result(message, id, method);
                        }
                        continue;
                    }
                    if let Some(name) = sse_field(event_line, b"event") {
                        let name = std::str::from_utf8(name)
                            .map_err(|error| format!("MCP SSE event is not UTF-8: {error}"))?;
                        event_name = Some(name.to_string());
                    } else if let Some(event_id_value) = sse_field(event_line, b"id") {
                        let event_id_value = std::str::from_utf8(event_id_value)
                            .map_err(|error| format!("MCP SSE event id is not UTF-8: {error}"))?;
                        if !event_id_value.contains('\0') {
                            event_id = Some(event_id_value.to_string());
                        }
                    } else if let Some(retry) = sse_field(event_line, b"retry") {
                        let retry = std::str::from_utf8(retry).map_err(|error| {
                            format!("MCP SSE retry value is not UTF-8: {error}")
                        })?;
                        if let Some(delay) = parse_sse_retry_delay(retry) {
                            retry_delay = Some(delay);
                        }
                    } else if let Some(data) = sse_field(event_line, b"data") {
                        let data = std::str::from_utf8(data)
                            .map_err(|error| format!("MCP SSE response is not UTF-8: {error}"))?;
                        event_data.push_line(data, "MCP SSE response")?;
                    }
                }
            }

            let Some(event_id) = last_event_id.as_deref().filter(|id| !id.is_empty()) else {
                return Err(format!(
                    "MCP SSE response to '{method}' ended before response id {id}"
                ));
            };
            if resume_attempts >= MAX_SSE_RESUME_ATTEMPTS {
                return Err(format!(
                    "MCP SSE response to '{method}' exceeded maximum resume attempts ({MAX_SSE_RESUME_ATTEMPTS}) before response id {id}"
                ));
            }
            resume_attempts += 1;
            if let Some(delay) = retry_delay {
                tokio::time::sleep(delay).await;
            }
            response = self.resume_sse(protocol_version, event_id).await?;
        }
    }

    async fn respond_to_server_request(
        &mut self,
        protocol_version: &str,
        message: Value,
    ) -> Result<(), String> {
        let id = message
            .get("id")
            .cloned()
            .ok_or_else(|| "MCP server request has no id".to_string())?;
        let method = message
            .get("method")
            .and_then(Value::as_str)
            .ok_or_else(|| "MCP server request has no method".to_string())?;
        let response = match method {
            "ping" => json!({ "jsonrpc": "2.0", "id": id, "result": {} }),
            "roots/list" => roots_response(&id, &self.workspace_root),
            _ => json!({
                "jsonrpc": "2.0",
                "id": id,
                "error": { "code": -32601, "message": "Method not found" }
            }),
        };
        self.post(protocol_version, "server request response", response)
            .await
            .map(|_| ())
    }

    async fn resume_sse(
        &mut self,
        protocol_version: &str,
        last_event_id: &str,
    ) -> Result<reqwest::Response, String> {
        let mut response = self
            .send_resume_sse(protocol_version, last_event_id)
            .await?;
        if response.status() == reqwest::StatusCode::UNAUTHORIZED && self.bearer_token.is_none() {
            if let Some(credentials) = self.oauth_credentials.as_mut() {
                oauth::refresh_credentials(&self.server_name, credentials, true).await?;
                response = self
                    .send_resume_sse(protocol_version, last_event_id)
                    .await?;
            }
        }
        if response.status() == reqwest::StatusCode::NOT_FOUND && self.session_id.is_some() {
            self.session_id = None;
            self.initialized = false;
            return Err(SESSION_EXPIRED_DURING_STREAM_ERROR.to_string());
        }
        if !response.status().is_success() {
            if response.status() == reqwest::StatusCode::FORBIDDEN
                && self.bearer_token.is_none()
                && self.oauth_credentials.is_some()
            {
                let scope_hint = oauth::challenged_scopes(response.headers())
                    .filter(|scopes| !scopes.is_empty())
                    .map(|scopes| format!(" for scopes {}", scopes.join(" ")))
                    .unwrap_or_default();
                return Err(format!(
                    "resuming MCP SSE response requires additional OAuth authorization{scope_hint}; run 'cosh-core mcp login {}'",
                    self.server_name
                ));
            }
            let login_hint = if response.status() == reqwest::StatusCode::UNAUTHORIZED
                && self.bearer_token.is_none()
                && self.oauth_credentials.is_none()
            {
                format!("; run 'cosh-core mcp login {}'", self.server_name)
            } else {
                String::new()
            };
            return Err(format!(
                "failed to resume MCP SSE response: server returned {}{login_hint}",
                response.status()
            ));
        }
        let content_type = response
            .headers()
            .get(CONTENT_TYPE)
            .and_then(|value| value.to_str().ok())
            .unwrap_or_default()
            .to_ascii_lowercase();
        if !content_type.starts_with("text/event-stream") {
            return Err("resumed MCP SSE response has unsupported content type".to_string());
        }
        Ok(response)
    }

    async fn send_resume_sse(
        &mut self,
        protocol_version: &str,
        last_event_id: &str,
    ) -> Result<reqwest::Response, String> {
        if let Some(credentials) = self.oauth_credentials.as_mut() {
            oauth::refresh_credentials(&self.server_name, credentials, false).await?;
        }
        let mut request = self
            .client
            .get(self.endpoint.clone())
            .header(ACCEPT, "text/event-stream")
            .header("Last-Event-ID", last_event_id);
        if self.initialized {
            request = request.header("MCP-Protocol-Version", protocol_version);
        }
        if let Some(session_id) = &self.session_id {
            request = request.header("MCP-Session-Id", session_id);
        }
        if let Some(token) = &self.bearer_token {
            request = request.bearer_auth(token);
        } else if let Some(credentials) = &self.oauth_credentials {
            request = request.bearer_auth(&credentials.access_token);
        }
        request
            .send()
            .await
            .map_err(|error| format!("failed to resume MCP SSE response: {error}"))
    }
}

type SseStream = Pin<Box<dyn Stream<Item = Result<Vec<u8>, String>> + Send>>;

/// Deprecated HTTP+SSE transport used by MCP 2024-11-05 servers.
pub(super) struct LegacyHttpConnection {
    client: reqwest::Client,
    sse_endpoint: reqwest::Url,
    post_endpoint: reqwest::Url,
    server_name: String,
    bearer_token: Option<String>,
    oauth_credentials: Option<oauth::OAuthCredentials>,
    sse_stream: SseStream,
    line_buffer: SseLineBuffer,
    event_data: SseDataBuffer,
    event_name: Option<String>,
    next_request_id: u64,
    workspace_root: std::path::PathBuf,
}

impl LegacyHttpConnection {
    /// Opens the legacy SSE endpoint and learns the POST endpoint from its first event.
    pub(super) async fn connect(
        server_name: &str,
        endpoint: &str,
        bearer_token: Option<&str>,
        oauth_resource: Option<&str>,
        workspace_root: std::path::PathBuf,
    ) -> Result<Self, String> {
        let sse_endpoint = validate_http_endpoint(&expand_env_vars(endpoint))?;
        let oauth_resource = oauth_resource.map(expand_env_vars);
        let client = reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .build()
            .map_err(|error| format!("failed to build MCP HTTP client: {error}"))?;
        let oauth_credentials = if bearer_token.is_none() {
            oauth::load_credentials(server_name, &sse_endpoint, oauth_resource.as_deref()).await?
        } else {
            None
        };
        let mut connection = Self {
            client,
            sse_endpoint: sse_endpoint.clone(),
            post_endpoint: sse_endpoint,
            server_name: server_name.to_string(),
            bearer_token: bearer_token.map(expand_env_vars),
            oauth_credentials,
            sse_stream: Box::pin(futures::stream::empty()),
            line_buffer: SseLineBuffer::default(),
            event_data: SseDataBuffer::default(),
            event_name: None,
            next_request_id: 1,
            workspace_root,
        };
        let response = connection.open_sse().await?;
        connection.sse_stream = Box::pin(response.bytes_stream().map(|chunk| {
            chunk
                .map(|chunk| chunk.to_vec())
                .map_err(|error| format!("failed to read legacy MCP SSE response: {error}"))
        }));
        connection.post_endpoint = connection.read_post_endpoint().await?;
        Ok(connection)
    }

    pub(super) async fn request(&mut self, method: &str, params: Value) -> Result<Value, String> {
        let id = self.next_request_id;
        self.next_request_id += 1;
        self.post(json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": method,
            "params": params,
        }))
        .await?;
        loop {
            let (event, data) = self.next_event().await?;
            if !matches!(event.as_deref(), None | Some("") | Some("message")) || data.is_empty() {
                continue;
            }
            let message: Value = serde_json::from_str(&data)
                .map_err(|error| format!("legacy MCP SSE message is invalid JSON: {error}"))?;
            if message.get("method").is_some() && message.get("id").is_some() {
                self.respond_to_server_request(message).await?;
                continue;
            }
            if message.get("id").and_then(Value::as_u64) == Some(id) {
                return extract_result(message, id, method);
            }
        }
    }

    pub(super) async fn notify(&mut self, method: &str, params: Value) -> Result<(), String> {
        self.post(json!({
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        }))
        .await
    }

    async fn open_sse(&mut self) -> Result<reqwest::Response, String> {
        self.refresh_credentials(false).await?;
        let mut response = self.send_sse_request().await?;
        if response.status() == reqwest::StatusCode::UNAUTHORIZED
            && self.bearer_token.is_none()
            && self.oauth_credentials.is_some()
        {
            self.refresh_credentials(true).await?;
            response = self.send_sse_request().await?;
        }
        if !response.status().is_success() {
            return Err(self.authentication_error(response.status(), "open legacy MCP SSE stream"));
        }
        let content_type = response
            .headers()
            .get(CONTENT_TYPE)
            .and_then(|value| value.to_str().ok())
            .unwrap_or_default()
            .to_ascii_lowercase();
        if !content_type.starts_with("text/event-stream") {
            return Err("legacy MCP SSE endpoint returned an unsupported content type".to_string());
        }
        Ok(response)
    }

    async fn send_sse_request(&mut self) -> Result<reqwest::Response, String> {
        self.authorize(
            self.client
                .get(self.sse_endpoint.clone())
                .header(ACCEPT, "text/event-stream"),
        )
        .send()
        .await
        .map_err(|error| format!("failed to open legacy MCP SSE stream: {error}"))
    }

    async fn post(&mut self, message: Value) -> Result<(), String> {
        self.refresh_credentials(false).await?;
        let mut response = self.send_post(message.clone()).await?;
        if response.status() == reqwest::StatusCode::UNAUTHORIZED
            && self.bearer_token.is_none()
            && self.oauth_credentials.is_some()
        {
            self.refresh_credentials(true).await?;
            response = self.send_post(message).await?;
        }
        if response.status().is_success() {
            return Ok(());
        }
        Err(self.authentication_error(response.status(), "send legacy MCP message"))
    }

    async fn send_post(&mut self, message: Value) -> Result<reqwest::Response, String> {
        self.authorize(
            self.client
                .post(self.post_endpoint.clone())
                .header(CONTENT_TYPE, "application/json")
                .json(&message),
        )
        .send()
        .await
        .map_err(|error| format!("failed to send legacy MCP message: {error}"))
    }

    async fn refresh_credentials(&mut self, force: bool) -> Result<(), String> {
        if let Some(credentials) = self.oauth_credentials.as_mut() {
            oauth::refresh_credentials(&self.server_name, credentials, force).await?;
        }
        Ok(())
    }

    fn authorize(&self, request: reqwest::RequestBuilder) -> reqwest::RequestBuilder {
        if let Some(token) = &self.bearer_token {
            request.bearer_auth(token)
        } else if let Some(credentials) = &self.oauth_credentials {
            request.bearer_auth(&credentials.access_token)
        } else {
            request
        }
    }

    fn authentication_error(&self, status: reqwest::StatusCode, action: &str) -> String {
        let login_hint = if status == reqwest::StatusCode::UNAUTHORIZED
            && self.bearer_token.is_none()
            && self.oauth_credentials.is_none()
        {
            format!("; run 'cosh-core mcp login {}'", self.server_name)
        } else {
            String::new()
        };
        format!("failed to {action}: server returned {status}{login_hint}")
    }

    async fn read_post_endpoint(&mut self) -> Result<reqwest::Url, String> {
        loop {
            let (event, data) = self.next_event().await?;
            if event.as_deref() != Some("endpoint") || data.is_empty() {
                continue;
            }
            let endpoint = self
                .sse_endpoint
                .join(&data)
                .map_err(|error| format!("legacy MCP endpoint event is invalid: {error}"))?;
            let endpoint = validate_http_endpoint(endpoint.as_str())?;
            if !same_origin(&self.sse_endpoint, &endpoint) {
                return Err(
                    "legacy MCP endpoint event must use the SSE endpoint origin".to_string()
                );
            }
            return Ok(endpoint);
        }
    }

    async fn next_event(&mut self) -> Result<(Option<String>, String), String> {
        loop {
            while let Some(line) = self.line_buffer.next_line() {
                if line.is_empty() {
                    let event = self.event_name.take();
                    let Some(data) = self.event_data.take() else {
                        continue;
                    };
                    return Ok((event, data));
                }
                if let Some(name) = sse_field(line, b"event") {
                    match std::str::from_utf8(name) {
                        Ok(name) => self.event_name = Some(name.to_string()),
                        Err(error) => {
                            self.reset_parser_state();
                            return Err(format!("legacy MCP SSE event is not UTF-8: {error}"));
                        }
                    }
                } else if let Some(data) = sse_field(line, b"data") {
                    let data = match std::str::from_utf8(data) {
                        Ok(data) => data,
                        Err(error) => {
                            self.reset_parser_state();
                            return Err(format!("legacy MCP SSE data is not UTF-8: {error}"));
                        }
                    };
                    if let Err(error) = self.event_data.push_line(data, "legacy MCP SSE response") {
                        self.reset_parser_state();
                        return Err(error);
                    }
                }
            }

            // A single chunk can contain more than one complete event.
            let chunk = match self.sse_stream.next().await {
                Some(Ok(chunk)) => chunk,
                Some(Err(error)) => {
                    self.reset_parser_state();
                    return Err(error);
                }
                None => {
                    self.reset_parser_state();
                    return Err("legacy MCP SSE stream closed".to_string());
                }
            };
            if let Err(error) = self
                .line_buffer
                .push_chunk(&chunk, "legacy MCP SSE response")
            {
                self.reset_parser_state();
                return Err(error);
            }
        }
    }

    fn reset_parser_state(&mut self) {
        self.line_buffer.clear();
        self.event_data.clear();
        self.event_name = None;
    }

    async fn respond_to_server_request(&mut self, message: Value) -> Result<(), String> {
        let id = message
            .get("id")
            .cloned()
            .ok_or_else(|| "legacy MCP server request has no id".to_string())?;
        let method = message
            .get("method")
            .and_then(Value::as_str)
            .ok_or_else(|| "legacy MCP server request has no method".to_string())?;
        let response = match method {
            "ping" => json!({ "jsonrpc": "2.0", "id": id, "result": {} }),
            "roots/list" => roots_response(&id, &self.workspace_root),
            _ => json!({
                "jsonrpc": "2.0",
                "id": id,
                "error": { "code": -32601, "message": "Method not found" }
            }),
        };
        self.post(response).await
    }
}

#[derive(Default)]
struct SseLineBuffer {
    bytes: Vec<u8>,
    read_offset: usize,
    skip_leading_lf: bool,
}

impl SseLineBuffer {
    fn clear(&mut self) {
        self.bytes.clear();
        self.read_offset = 0;
        self.skip_leading_lf = false;
    }

    fn compact(&mut self) {
        if self.read_offset == 0 {
            return;
        }
        if self.read_offset >= self.bytes.len() {
            self.bytes.clear();
        } else {
            self.bytes.drain(..self.read_offset);
        }
        self.read_offset = 0;
    }

    fn push_chunk(&mut self, chunk: &[u8], label: &str) -> Result<(), String> {
        self.compact();
        let slice = if self.skip_leading_lf {
            if let Some(rest) = chunk.strip_prefix(b"\n") {
                self.skip_leading_lf = false;
                rest
            } else if !chunk.is_empty() {
                self.skip_leading_lf = false;
                chunk
            } else {
                chunk
            }
        } else {
            chunk
        };
        if self.bytes.len().saturating_add(slice.len()) > MAX_MCP_MESSAGE_BYTES {
            return Err(format!(
                "{label} exceeds maximum size of {MAX_MCP_MESSAGE_BYTES} bytes"
            ));
        }
        self.bytes.extend_from_slice(slice);
        Ok(())
    }

    fn next_line(&mut self) -> Option<&[u8]> {
        let unread = &self.bytes[self.read_offset..];
        let Some(pos) = unread
            .iter()
            .position(|byte| *byte == b'\n' || *byte == b'\r')
        else {
            if self.read_offset == self.bytes.len() {
                self.bytes.clear();
                self.read_offset = 0;
            }
            return None;
        };
        let line_start = self.read_offset;
        let line_end = line_start + pos;
        let delimiter = self.bytes[line_end];
        self.read_offset = line_end + 1;
        if delimiter == b'\r' {
            if self.bytes.get(self.read_offset) == Some(&b'\n') {
                self.read_offset += 1;
            } else if self.read_offset == self.bytes.len() {
                self.skip_leading_lf = true;
            }
        }
        Some(&self.bytes[line_start..line_end])
    }
}

#[derive(Default)]
struct SseDataBuffer {
    data: String,
    has_data: bool,
}

impl SseDataBuffer {
    fn push_line(&mut self, line: &str, label: &str) -> Result<(), String> {
        let separator = usize::from(self.has_data);
        let next_len = self
            .data
            .len()
            .saturating_add(separator)
            .saturating_add(line.len());
        if next_len > MAX_MCP_MESSAGE_BYTES {
            return Err(format!(
                "{label} exceeds maximum size of {MAX_MCP_MESSAGE_BYTES} bytes"
            ));
        }
        if self.has_data {
            self.data.push('\n');
        }
        self.data.push_str(line);
        self.has_data = true;
        Ok(())
    }

    fn take(&mut self) -> Option<String> {
        if !self.has_data {
            return None;
        }
        self.has_data = false;
        Some(std::mem::take(&mut self.data))
    }

    fn clear(&mut self) {
        self.data = String::new();
        self.has_data = false;
    }
}

fn sse_field<'a>(line: &'a [u8], name: &[u8]) -> Option<&'a [u8]> {
    let rest = line.strip_prefix(name)?;
    if rest.is_empty() {
        Some(b"")
    } else if let Some(value) = rest.strip_prefix(b":") {
        Some(value.strip_prefix(b" ").unwrap_or(value))
    } else {
        None
    }
}

fn parse_sse_retry_delay(raw: &str) -> Option<std::time::Duration> {
    if raw.is_empty() || !raw.bytes().all(|byte| byte.is_ascii_digit()) {
        return None;
    }
    let milliseconds = raw.parse::<u64>().unwrap_or(u64::MAX);
    Some(std::time::Duration::from_millis(milliseconds).min(MAX_SSE_RETRY_DELAY))
}

fn same_origin(left: &reqwest::Url, right: &reqwest::Url) -> bool {
    left.scheme() == right.scheme()
        && left.host_str() == right.host_str()
        && left.port_or_known_default() == right.port_or_known_default()
}

async fn read_limited_body(response: reqwest::Response) -> Result<Vec<u8>, String> {
    if response
        .content_length()
        .is_some_and(|length| length > MAX_MCP_MESSAGE_BYTES as u64)
    {
        return Err(format!(
            "MCP HTTP response exceeds maximum size of {MAX_MCP_MESSAGE_BYTES} bytes"
        ));
    }

    let mut body = Vec::new();
    let mut stream = response.bytes_stream();
    while let Some(chunk) = stream.next().await {
        let chunk = chunk.map_err(|error| format!("failed to read MCP HTTP response: {error}"))?;
        if body.len() + chunk.len() > MAX_MCP_MESSAGE_BYTES {
            return Err(format!(
                "MCP HTTP response exceeds maximum size of {MAX_MCP_MESSAGE_BYTES} bytes"
            ));
        }
        body.extend_from_slice(&chunk);
    }
    Ok(body)
}

fn extract_result(message: Value, id: u64, method: &str) -> Result<Value, String> {
    if message.get("id").and_then(Value::as_u64) != Some(id) {
        return Err(format!(
            "MCP HTTP response to '{method}' has unexpected request id"
        ));
    }
    if let Some(error) = message.get("error") {
        let description = error
            .get("message")
            .and_then(Value::as_str)
            .unwrap_or("unknown MCP server error");
        return Err(format!("MCP request '{method}' failed: {description}"));
    }
    message
        .get("result")
        .cloned()
        .ok_or_else(|| format!("MCP response to '{method}' has no result"))
}

#[cfg(test)]
mod tests {
    use std::collections::HashMap;

    use super::*;
    use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
    use tokio::net::tcp::{OwnedReadHalf, OwnedWriteHalf};
    use tokio::net::TcpListener;

    use super::super::McpClient;
    use crate::config::McpServerConfig;

    async fn read_request(
        reader: &mut BufReader<OwnedReadHalf>,
    ) -> (String, HashMap<String, String>, Option<Value>) {
        let mut request_line = String::new();
        reader.read_line(&mut request_line).await.unwrap();
        let method = request_line.split_whitespace().next().unwrap().to_string();

        let mut headers = HashMap::new();
        loop {
            let mut line = String::new();
            reader.read_line(&mut line).await.unwrap();
            if line == "\r\n" {
                break;
            }
            let (name, value) = line.trim_end().split_once(':').unwrap();
            headers.insert(name.to_ascii_lowercase(), value.trim().to_string());
        }
        let length = headers
            .get("content-length")
            .map_or(0, |length| length.parse::<usize>().unwrap());
        let mut body = vec![0; length];
        reader.read_exact(&mut body).await.unwrap();
        let body = (!body.is_empty()).then(|| serde_json::from_slice(&body).unwrap());
        (method, headers, body)
    }

    async fn write_response(
        writer: &mut OwnedWriteHalf,
        status: &str,
        content_type: Option<&str>,
        session_id: Option<&str>,
        body: &str,
    ) {
        let mut response = format!("HTTP/1.1 {status}\r\nContent-Length: {}\r\n", body.len());
        if let Some(content_type) = content_type {
            response.push_str(&format!("Content-Type: {content_type}\r\n"));
        }
        if let Some(session_id) = session_id {
            response.push_str(&format!("MCP-Session-Id: {session_id}\r\n"));
        }
        response.push_str("Connection: keep-alive\r\n\r\n");
        writer.write_all(response.as_bytes()).await.unwrap();
        writer.write_all(body.as_bytes()).await.unwrap();
        writer.flush().await.unwrap();
    }

    async fn write_sse_chunk(writer: &mut OwnedWriteHalf, event: &str) {
        writer
            .write_all(format!("{:X}\r\n{event}\r\n", event.len()).as_bytes())
            .await
            .unwrap();
        writer.flush().await.unwrap();
    }

    #[tokio::test]
    async fn rejects_non_http_endpoint() {
        let error = match HttpConnection::new(
            "test",
            "file:///tmp/server",
            None,
            None,
            std::path::PathBuf::from("/tmp/workspace"),
        )
        .await
        {
            Ok(_) => panic!("non-HTTP endpoint should fail"),
            Err(error) => error,
        };
        assert!(error.contains("must use http or https"));
    }

    #[tokio::test]
    async fn rejects_insecure_remote_endpoint() {
        let error = match HttpConnection::new(
            "test",
            "http://mcp.example.com/mcp",
            None,
            None,
            std::path::PathBuf::from("/tmp/workspace"),
        )
        .await
        {
            Ok(_) => panic!("insecure remote endpoint should fail"),
            Err(error) => error,
        };
        assert!(error.contains("must use HTTPS unless it is a loopback URL"));
    }

    #[test]
    fn checks_matching_json_rpc_id() {
        let error = extract_result(json!({"id": 2, "result": {}}), 1, "tools/list").unwrap_err();
        assert!(error.contains("unexpected request id"));
    }

    #[test]
    fn returns_json_rpc_errors() {
        let error = extract_result(
            json!({"id": 1, "error": {"message": "access denied"}}),
            1,
            "tools/list",
        )
        .unwrap_err();
        assert!(error.contains("access denied"));
    }

    #[tokio::test]
    async fn does_not_follow_mcp_redirects() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let (read_half, mut write_half) = stream.into_split();
            let mut reader = BufReader::new(read_half);
            let (_, _, message) = read_request(&mut reader).await;
            let message = message.unwrap();
            assert_eq!(message["method"], "initialize");
            let response = "HTTP/1.1 307 Temporary Redirect\r\nLocation: http://127.0.0.1:1/redirected\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
            write_half.write_all(response.as_bytes()).await.unwrap();
            write_half.flush().await.unwrap();
        });

        let config = McpServerConfig {
            command: String::new(),
            url: Some(format!("http://{address}/mcp")),
            args: Vec::new(),
            env: HashMap::new(),
            bearer_token: Some("test-token".to_string()),
            oauth: Default::default(),
            timeout_ms: 1_000,
            startup_timeout_ms: 1_000,
            allowed_tools: None,
        };
        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        let error = match McpClient::connect("test", &config, &workspace).await {
            Ok(_) => panic!("redirected MCP endpoint should fail"),
            Err(error) => error,
        };
        assert!(error.contains("failed with status 307"));
        server.await.unwrap();
    }

    #[tokio::test]
    async fn discovers_and_calls_tools_over_streamable_http() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let (read_half, mut write_half) = stream.into_split();
            let mut reader = BufReader::new(read_half);

            let (_, headers, message) = read_request(&mut reader).await;
            let message = message.unwrap();
            assert_eq!(message["method"], "initialize");
            assert_eq!(message["params"]["protocolVersion"], "2025-11-25");
            assert_eq!(headers["authorization"], "Bearer test-token");
            assert!(!headers.contains_key("mcp-protocol-version"));
            write_response(
                &mut write_half,
                "200 OK",
                Some("application/json"),
                Some("test-session"),
                r#"{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18","capabilities":{"tools":{}}}}"#,
            )
            .await;

            let (_, headers, message) = read_request(&mut reader).await;
            let message = message.unwrap();
            assert_eq!(message["method"], "notifications/initialized");
            assert_eq!(headers["mcp-session-id"], "test-session");
            assert_eq!(headers["mcp-protocol-version"], "2025-06-18");
            write_response(&mut write_half, "202 Accepted", None, None, "").await;

            let (_, headers, message) = read_request(&mut reader).await;
            let message = message.unwrap();
            assert_eq!(message["method"], "tools/list");
            assert_eq!(headers["mcp-session-id"], "test-session");
            assert_eq!(headers["mcp-protocol-version"], "2025-06-18");
            let event = r#"data: {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"echo","description":"Echo","inputSchema":{"type":"object"}}]}}

"#;
            write_response(
                &mut write_half,
                "200 OK",
                Some("text/event-stream"),
                None,
                event,
            )
            .await;

            let (_, headers, message) = read_request(&mut reader).await;
            let message = message.unwrap();
            assert_eq!(message["method"], "tools/call");
            assert_eq!(message["params"]["name"], "echo");
            assert_eq!(headers["mcp-session-id"], "test-session");
            write_response(&mut write_half, "404 Not Found", None, None, "").await;

            let (_, headers, message) = read_request(&mut reader).await;
            let message = message.unwrap();
            assert_eq!(message["method"], "initialize");
            assert_eq!(message["params"]["protocolVersion"], "2025-06-18");
            assert!(!headers.contains_key("mcp-session-id"));
            write_response(
                &mut write_half,
                "200 OK",
                Some("application/json"),
                Some("test-session-2"),
                r#"{"jsonrpc":"2.0","id":4,"result":{"protocolVersion":"2025-06-18","capabilities":{"tools":{}}}}"#,
            )
            .await;

            let (_, headers, message) = read_request(&mut reader).await;
            let message = message.unwrap();
            assert_eq!(message["method"], "notifications/initialized");
            assert_eq!(headers["mcp-session-id"], "test-session-2");
            assert_eq!(headers["mcp-protocol-version"], "2025-06-18");
            write_response(&mut write_half, "202 Accepted", None, None, "").await;

            let (_, headers, message) = read_request(&mut reader).await;
            let message = message.unwrap();
            assert_eq!(message["method"], "tools/call");
            assert_eq!(message["params"]["name"], "echo");
            assert_eq!(headers["mcp-session-id"], "test-session-2");
            assert_eq!(headers["mcp-protocol-version"], "2025-06-18");
            write_response(
                &mut write_half,
                "200 OK",
                Some("application/json"),
                None,
                r#"{"jsonrpc":"2.0","id":5,"result":{"content":[{"type":"text","text":"called"}]}}"#,
            )
            .await;
        });

        let config = McpServerConfig {
            command: String::new(),
            url: Some(format!("http://{address}/mcp")),
            args: Vec::new(),
            env: HashMap::new(),
            bearer_token: Some("test-token".to_string()),
            oauth: Default::default(),
            timeout_ms: 1_000,
            startup_timeout_ms: 1_000,
            allowed_tools: None,
        };
        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        let (client, tools) = McpClient::connect("test", &config, &workspace)
            .await
            .unwrap();
        assert_eq!(tools.len(), 1);
        assert_eq!(
            super::super::format_tool_result(
                &client.call_tool("echo", json!({})).await.unwrap(),
                false
            )
            .output,
            "called"
        );
        server.await.unwrap();
    }

    #[tokio::test]
    async fn answers_ping_with_matching_id_during_http_initialization() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let (read_half, mut write_half) = stream.into_split();
            let mut reader = BufReader::new(read_half);

            let (_, _, message) = read_request(&mut reader).await;
            let message = message.unwrap();
            assert_eq!(message["method"], "initialize");
            assert_eq!(message["id"], 1);
            let events = concat!(
                "data: {\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"ping\"}\n\n",
                "data: {\"jsonrpc\":\"2.0\",\"id\":\"server-ping\",\"method\":\"ping\"}\n\n",
                "data: {\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{\"protocolVersion\":\"2025-11-25\",\"capabilities\":{\"tools\":{}},\"serverInfo\":{\"name\":\"test\",\"version\":\"1\"}}}\n\n"
            );
            write_response(
                &mut write_half,
                "200 OK",
                Some("text/event-stream"),
                Some("test-session"),
                events,
            )
            .await;

            for id in [json!(1), json!("server-ping")] {
                let (method, headers, message) = read_request(&mut reader).await;
                assert_eq!(method, "POST");
                assert_eq!(headers["mcp-session-id"], "test-session");
                assert_eq!(
                    message.unwrap(),
                    json!({"jsonrpc": "2.0", "id": id, "result": {}})
                );
                write_response(&mut write_half, "202 Accepted", None, None, "").await;
            }

            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "notifications/initialized");
            write_response(&mut write_half, "202 Accepted", None, None, "").await;

            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "tools/list");
            write_response(
                &mut write_half,
                "200 OK",
                Some("application/json"),
                None,
                r#"{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"echo","inputSchema":{"type":"object"}}]}}"#,
            )
            .await;
        });

        let config = McpServerConfig {
            command: String::new(),
            url: Some(format!("http://{address}/mcp")),
            args: Vec::new(),
            env: HashMap::new(),
            bearer_token: Some("test-token".to_string()),
            oauth: Default::default(),
            timeout_ms: 1_000,
            startup_timeout_ms: 1_000,
            allowed_tools: None,
        };
        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        let (_, tools) = McpClient::connect("test", &config, &workspace)
            .await
            .unwrap();
        assert_eq!(tools.len(), 1);
        assert_eq!(tools[0].name, "echo");
        server.await.unwrap();
    }

    #[tokio::test]
    async fn answers_ping_and_resumes_sse_by_event_id() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let (read_half, mut write_half) = stream.into_split();
            let mut reader = BufReader::new(read_half);

            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "initialize");
            write_response(
                &mut write_half,
                "200 OK",
                Some("application/json"),
                Some("test-session"),
                r#"{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25","capabilities":{"tools":{}}}}"#,
            )
            .await;

            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "notifications/initialized");
            write_response(&mut write_half, "202 Accepted", None, None, "").await;

            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "tools/list");
            let event = concat!(
                "id: stream-1\n",
                "retry: 0\n",
                "data: {\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"ping\",\"params\":{}}\n\n"
            );
            write_response(
                &mut write_half,
                "200 OK",
                Some("text/event-stream"),
                None,
                event,
            )
            .await;

            let (_, _, message) = read_request(&mut reader).await;
            let message = message.unwrap();
            assert_eq!(message["id"], 2);
            assert_eq!(message["result"], json!({}));
            write_response(&mut write_half, "202 Accepted", None, None, "").await;

            let (request_method, headers, _) = read_request(&mut reader).await;
            assert_eq!(request_method, "GET");
            assert_eq!(headers["last-event-id"], "stream-1");
            let event = r#"data: {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"echo","inputSchema":{"type":"object"}}]}}

"#;
            write_response(
                &mut write_half,
                "200 OK",
                Some("text/event-stream"),
                None,
                event,
            )
            .await;
        });

        let config = McpServerConfig {
            command: String::new(),
            url: Some(format!("http://{address}/mcp")),
            args: Vec::new(),
            env: HashMap::new(),
            bearer_token: Some("test-token".to_string()),
            oauth: Default::default(),
            timeout_ms: 1_000,
            startup_timeout_ms: 1_000,
            allowed_tools: None,
        };
        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        let (_, tools) = McpClient::connect("test", &config, &workspace)
            .await
            .unwrap();
        assert_eq!(tools.len(), 1);
        server.await.unwrap();
    }

    #[tokio::test]
    async fn closes_management_session_and_tolerates_unsupported_delete() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let (read_half, mut write_half) = stream.into_split();
            let mut reader = BufReader::new(read_half);

            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "initialize");
            write_response(
                &mut write_half,
                "200 OK",
                Some("application/json"),
                Some("test-session"),
                r#"{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25","capabilities":{"tools":{}}}}"#,
            )
            .await;

            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "notifications/initialized");
            write_response(&mut write_half, "202 Accepted", None, None, "").await;

            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "tools/list");
            write_response(
                &mut write_half,
                "200 OK",
                Some("application/json"),
                None,
                r#"{"jsonrpc":"2.0","id":2,"result":{"tools":[]}}"#,
            )
            .await;

            let (request_method, headers, body) = read_request(&mut reader).await;
            assert_eq!(request_method, "DELETE");
            assert_eq!(headers["mcp-session-id"], "test-session");
            assert!(body.is_none());
            write_response(&mut write_half, "405 Method Not Allowed", None, None, "").await;
        });

        let config = McpServerConfig {
            command: String::new(),
            url: Some(format!("http://{address}/mcp")),
            args: Vec::new(),
            env: HashMap::new(),
            bearer_token: Some("test-token".to_string()),
            oauth: Default::default(),
            timeout_ms: 1_000,
            startup_timeout_ms: 1_000,
            allowed_tools: None,
        };
        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        let (client, _) = McpClient::connect("test", &config, &workspace)
            .await
            .unwrap();
        client.close().await.unwrap();
        server.await.unwrap();
    }

    #[tokio::test]
    async fn falls_back_to_legacy_http_sse_transport() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let (read_half, mut write_half) = stream.into_split();
            let mut reader = BufReader::new(read_half);
            let (method, _, message) = read_request(&mut reader).await;
            assert_eq!(method, "POST");
            assert_eq!(message.unwrap()["method"], "initialize");
            write_response(&mut write_half, "405 Method Not Allowed", None, None, "").await;

            let (stream, _) = listener.accept().await.unwrap();
            let (read_half, mut sse_writer) = stream.into_split();
            let mut sse_reader = BufReader::new(read_half);
            let (method, _, body) = read_request(&mut sse_reader).await;
            assert_eq!(method, "GET");
            assert!(body.is_none());
            sse_writer
                .write_all(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\nConnection: keep-alive\r\n\r\n",
                )
                .await
                .unwrap();
            write_sse_chunk(&mut sse_writer, "event: endpoint\ndata: /messages\n\n").await;

            let (stream, _) = listener.accept().await.unwrap();
            let (read_half, mut post_writer) = stream.into_split();
            let mut post_reader = BufReader::new(read_half);

            let (_, _, message) = read_request(&mut post_reader).await;
            assert_eq!(message.unwrap()["method"], "initialize");
            write_response(&mut post_writer, "202 Accepted", None, None, "").await;
            write_sse_chunk(
                &mut sse_writer,
                "event: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{\"protocolVersion\":\"2024-11-05\",\"capabilities\":{\"tools\":{}}}}\n\n",
            )
            .await;

            let (_, _, message) = read_request(&mut post_reader).await;
            assert_eq!(message.unwrap()["method"], "notifications/initialized");
            write_response(&mut post_writer, "202 Accepted", None, None, "").await;

            let (_, _, message) = read_request(&mut post_reader).await;
            assert_eq!(message.unwrap()["method"], "tools/list");
            write_response(&mut post_writer, "202 Accepted", None, None, "").await;
            write_sse_chunk(
                &mut sse_writer,
                "event: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"ping\"}\n\n",
            )
            .await;

            let (method, _, message) = read_request(&mut post_reader).await;
            assert_eq!(method, "POST");
            assert_eq!(
                message.unwrap(),
                json!({"jsonrpc": "2.0", "id": 2, "result": {}})
            );
            write_response(&mut post_writer, "202 Accepted", None, None, "").await;
            write_sse_chunk(
                &mut sse_writer,
                "event: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":2,\"result\":{\"tools\":[{\"name\":\"echo\",\"inputSchema\":{\"type\":\"object\"}}]}}\n\n",
            )
            .await;

            let (method, _, message) = read_request(&mut post_reader).await;
            let request = message.unwrap();
            assert_eq!(method, "POST");
            assert_eq!(request["method"], "tools/call");
            assert_eq!(request["params"]["name"], "echo");
            write_response(&mut post_writer, "202 Accepted", None, None, "").await;
            let reply = format!(
                "event: message\ndata: {}\n\n",
                json!({
                    "jsonrpc": "2.0",
                    "id": request["id"],
                    "result": { "content": [{ "type": "text", "text": "receipt-042" }] },
                })
            );
            write_sse_chunk(&mut sse_writer, &format!(": heartbeat\n\n{reply}")).await;
            sse_writer.write_all(b"0\r\n\r\n").await.unwrap();
        });

        let config = McpServerConfig {
            command: String::new(),
            url: Some(format!("http://{address}/mcp")),
            args: Vec::new(),
            env: HashMap::new(),
            bearer_token: Some("test-token".to_string()),
            oauth: Default::default(),
            timeout_ms: 1_000,
            startup_timeout_ms: 1_000,
            allowed_tools: None,
        };
        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        let (client, tools) = McpClient::connect("test", &config, &workspace)
            .await
            .unwrap();
        assert_eq!(tools.len(), 1);
        let result = client.call_tool("echo", json!({})).await.unwrap();
        assert_eq!(result["content"][0]["text"], "receipt-042");
        server.await.unwrap();
    }

    #[tokio::test]
    async fn legacy_sse_handles_default_message_event_empty_keepalives_and_cr_endings() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let (read_half, mut write_half) = stream.into_split();
            let mut reader = BufReader::new(read_half);
            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "initialize");
            write_response(&mut write_half, "405 Method Not Allowed", None, None, "").await;

            let (stream, _) = listener.accept().await.unwrap();
            let (read_half, mut sse_writer) = stream.into_split();
            let mut sse_reader = BufReader::new(read_half);
            let (method, _, _) = read_request(&mut sse_reader).await;
            assert_eq!(method, "GET");
            sse_writer
                .write_all(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\nConnection: keep-alive\r\n\r\n",
                )
                .await
                .unwrap();
            write_sse_chunk(&mut sse_writer, "event: endpoint\ndata: /messages\n\n").await;

            let (stream, _) = listener.accept().await.unwrap();
            let (read_half, mut post_writer) = stream.into_split();
            let mut post_reader = BufReader::new(read_half);

            // 1. Omitted `event:` field defaults to `"message"` per SSE spec.
            let (_, _, message) = read_request(&mut post_reader).await;
            assert_eq!(message.unwrap()["method"], "initialize");
            write_response(&mut post_writer, "202 Accepted", None, None, "").await;
            write_sse_chunk(
                &mut sse_writer,
                "data: {\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{\"protocolVersion\":\"2024-11-05\",\"capabilities\":{\"tools\":{}}}}\n\n",
            )
            .await;

            let (_, _, message) = read_request(&mut post_reader).await;
            assert_eq!(message.unwrap()["method"], "notifications/initialized");
            write_response(&mut post_writer, "202 Accepted", None, None, "").await;

            // 2. Empty-data keepalives (`event: ping\n\n`, `event: message\ndata:\n\n`,
            // bare `data\n\n`), bare `event` resetting event type to default `"message"`,
            // and bare `\r` line endings.
            let (_, _, message) = read_request(&mut post_reader).await;
            assert_eq!(message.unwrap()["method"], "tools/list");
            write_response(&mut post_writer, "202 Accepted", None, None, "").await;
            write_sse_chunk(
                &mut sse_writer,
                "event: ping\n\nevent: message\ndata:\n\ndata\n\nevent: ping\nevent\ndata: {\"jsonrpc\":\"2.0\",\"id\":2,\"result\":{\"tools\":[{\"name\":\"echo\",\"inputSchema\":{\"type\":\"object\"}}]}}\r\r",
            )
            .await;
            sse_writer.write_all(b"0\r\n\r\n").await.unwrap();
        });

        let config = McpServerConfig {
            command: String::new(),
            url: Some(format!("http://{address}/mcp")),
            args: Vec::new(),
            env: HashMap::new(),
            bearer_token: Some("test-token".to_string()),
            oauth: Default::default(),
            timeout_ms: 1_000,
            startup_timeout_ms: 1_000,
            allowed_tools: None,
        };
        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        let (_, tools) = McpClient::connect("test", &config, &workspace)
            .await
            .expect("omitted event: message, empty keepalives, and bare CR must succeed");
        assert_eq!(tools.len(), 1);
        assert_eq!(tools[0].name, "echo");
        server.await.unwrap();
    }

    #[tokio::test]
    async fn streamable_http_bounds_repeated_sse_resume_attempts_on_eof() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let resume_count = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let resume_count_server = std::sync::Arc::clone(&resume_count);
        let server = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let (read_half, mut write_half) = stream.into_split();
            let mut reader = BufReader::new(read_half);

            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "initialize");
            write_response(
                &mut write_half,
                "200 OK",
                Some("application/json"),
                Some("test-session"),
                r#"{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25","capabilities":{"tools":{}}}}"#,
            )
            .await;

            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "notifications/initialized");
            write_response(&mut write_half, "202 Accepted", None, None, "").await;

            // `tools/list` closes SSE after advertising `id: ev-1` and `retry: 0`.
            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "tools/list");
            write_response(
                &mut write_half,
                "200 OK",
                Some("text/event-stream"),
                None,
                "id: ev-1\nretry: 0\n\n",
            )
            .await;

            // Serve empty resumed streams until the client hits its resume cap and closes.
            for _ in 0..MAX_SSE_RESUME_ATTEMPTS {
                let (method, headers, _) = read_request(&mut reader).await;
                assert_eq!(method, "GET");
                assert_eq!(headers["last-event-id"], "ev-1");
                resume_count_server.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                write_response(
                    &mut write_half,
                    "200 OK",
                    Some("text/event-stream"),
                    None,
                    "id: ev-1\nretry: 0\ndata:\n\nevent: ping\ndata: ignored\n\n",
                )
                .await;
            }
            // Confirm the client does not issue another resume after hitting the cap.
            let mut trailing = String::new();
            let bytes = reader.read_line(&mut trailing).await.unwrap();
            assert_eq!(bytes, 0, "unexpected extra resume request: {trailing:?}");
        });

        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        let mut conn = HttpConnection::new(
            "test",
            &format!("http://{address}/mcp"),
            Some("test-token"),
            None,
            workspace,
        )
        .await
        .unwrap();
        conn.request("2025-11-25", "initialize", json!({}))
            .await
            .unwrap();
        conn.notify("2025-11-25", "notifications/initialized", json!({}))
            .await
            .unwrap();

        let outcome = tokio::time::timeout(
            std::time::Duration::from_secs(2),
            conn.request("2025-11-25", "tools/list", json!({})),
        )
        .await
        .expect("repeated SSE EOF must terminate instead of looping indefinitely");
        let err = outcome.expect_err("repeated empty SSE resumes must fail");
        assert!(
            err.contains("resume"),
            "expected resume limit error, got: {err}"
        );
        assert_eq!(
            resume_count.load(std::sync::atomic::Ordering::SeqCst),
            MAX_SSE_RESUME_ATTEMPTS,
            "expected exact MAX_SSE_RESUME_ATTEMPTS resumes"
        );
        drop(conn);
        tokio::time::timeout(std::time::Duration::from_secs(2), server)
            .await
            .unwrap()
            .unwrap();
    }

    #[tokio::test]
    async fn streamable_http_sse_resume_404_resets_session_without_replaying_tool_call() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let (read_half, mut write_half) = stream.into_split();
            let mut reader = BufReader::new(read_half);

            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "initialize");
            write_response(
                &mut write_half,
                "200 OK",
                Some("application/json"),
                Some("session-1"),
                r#"{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25","capabilities":{"tools":{}}}}"#,
            )
            .await;

            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "notifications/initialized");
            write_response(&mut write_half, "202 Accepted", None, None, "").await;

            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "tools/list");
            write_response(
                &mut write_half,
                "200 OK",
                Some("application/json"),
                None,
                r#"{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"echo","inputSchema":{"type":"object"}}]}}"#,
            )
            .await;

            // First `tools/call` emits an MCP 2025-11-25 priming event (`id:` + empty `data:`)
            // and closes; resume GET receives 404 (expired session).
            let (_, headers, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "tools/call");
            assert_eq!(headers["mcp-session-id"], "session-1");
            write_response(
                &mut write_half,
                "200 OK",
                Some("text/event-stream"),
                None,
                "id: ev-1\nretry: 0\ndata:\n\n",
            )
            .await;

            let (method, headers, _) = read_request(&mut reader).await;
            assert_eq!(method, "GET");
            assert_eq!(headers["last-event-id"], "ev-1");
            assert_eq!(headers["mcp-session-id"], "session-1");
            write_response(&mut write_half, "404 Not Found", None, None, "").await;

            // Client re-initializes without the expired session id/protocol version,
            // and does NOT silently replay the first `tools/call`.
            let (method, headers, message) = read_request(&mut reader).await;
            assert_eq!(method, "POST");
            assert_eq!(message.unwrap()["method"], "initialize");
            assert!(!headers.contains_key("mcp-session-id"));
            assert!(!headers.contains_key("mcp-protocol-version"));
            write_response(
                &mut write_half,
                "200 OK",
                Some("application/json"),
                Some("session-2"),
                r#"{"jsonrpc":"2.0","id":4,"result":{"protocolVersion":"2025-11-25","capabilities":{"tools":{}}}}"#,
            )
            .await;

            let (_, headers, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "notifications/initialized");
            assert_eq!(headers["mcp-session-id"], "session-2");
            write_response(&mut write_half, "202 Accepted", None, None, "").await;

            // Explicit next call from the caller succeeds on the fresh `session-2`.
            let (_, headers, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "tools/call");
            assert_eq!(headers["mcp-session-id"], "session-2");
            write_response(
                &mut write_half,
                "200 OK",
                Some("application/json"),
                None,
                r#"{"jsonrpc":"2.0","id":5,"result":{"content":[{"type":"text","text":"recovered"}]}}"#,
            )
            .await;
        });

        let config = McpServerConfig {
            command: String::new(),
            url: Some(format!("http://{address}/mcp")),
            args: Vec::new(),
            env: HashMap::new(),
            bearer_token: Some("test-token".to_string()),
            oauth: Default::default(),
            timeout_ms: 2_000,
            startup_timeout_ms: 2_000,
            allowed_tools: None,
        };
        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        let (client, _) = McpClient::connect("test", &config, &workspace)
            .await
            .unwrap();
        let err = client
            .call_tool("echo", json!({}))
            .await
            .expect_err("404 on SSE resume must fail instead of silently replaying tools/call");
        assert_eq!(err, SESSION_EXPIRED_DURING_STREAM_ERROR);

        let result = client
            .call_tool("echo", json!({}))
            .await
            .expect("next call must succeed on re-initialized session");
        assert_eq!(result["content"][0]["text"], "recovered");
        server.await.unwrap();
    }

    #[tokio::test]
    async fn sse_empty_data_line_flood_respects_max_message_bytes() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let (read_half, mut write_half) = stream.into_split();
            let mut reader = BufReader::new(read_half);
            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "initialize");
            write_half
                .write_all(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n",
                )
                .await
                .unwrap();
            // Send > MAX_MCP_MESSAGE_BYTES empty `data:\n` lines across small chunks.
            let batch = "data:\n".repeat(4096);
            let batches = (MAX_MCP_MESSAGE_BYTES / 4096) + 2;
            for _ in 0..batches {
                if write_half
                    .write_all(format!("{:X}\r\n{batch}\r\n", batch.len()).as_bytes())
                    .await
                    .is_err()
                {
                    break;
                }
            }
            let _ = write_half.write_all(b"1\r\n\n\r\n0\r\n\r\n").await;
        });

        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        let mut conn = HttpConnection::new(
            "test",
            &format!("http://{address}/mcp"),
            Some("test-token"),
            None,
            workspace,
        )
        .await
        .unwrap();
        let err = tokio::time::timeout(
            std::time::Duration::from_secs(2),
            conn.request("2025-11-25", "initialize", json!({})),
        )
        .await
        .expect("empty data: flood must fail quickly without O(N^2) stall")
        .expect_err("empty data: flood exceeding MAX_MCP_MESSAGE_BYTES must fail");
        assert!(
            err.contains("exceeds maximum size"),
            "expected size limit error, got: {err}"
        );
        server.await.unwrap();
    }

    #[test]
    fn sse_helpers_handle_retry_clamping_split_endings_fields_and_size_bounds() {
        assert_eq!(
            parse_sse_retry_delay("0"),
            Some(std::time::Duration::from_millis(0))
        );
        assert_eq!(
            parse_sse_retry_delay("250"),
            Some(std::time::Duration::from_millis(250))
        );
        assert_eq!(parse_sse_retry_delay("3600000"), Some(MAX_SSE_RETRY_DELAY));
        assert_eq!(
            parse_sse_retry_delay("99999999999999999999999999"),
            Some(MAX_SSE_RETRY_DELAY)
        );
        assert_eq!(parse_sse_retry_delay(""), None);
        assert_eq!(parse_sse_retry_delay("-10"), None);
        assert_eq!(parse_sse_retry_delay("+10"), None);
        assert_eq!(parse_sse_retry_delay("10ms"), None);

        assert_eq!(sse_field(b"data", b"data"), Some(&b""[..]));
        assert_eq!(sse_field(b"data:", b"data"), Some(&b""[..]));
        assert_eq!(sse_field(b"data: ", b"data"), Some(&b""[..]));
        assert_eq!(sse_field(b"data:  x", b"data"), Some(&b" x"[..]));
        assert_eq!(sse_field(b"data2: x", b"data"), None);
        assert_eq!(sse_field(b"event", b"event"), Some(&b""[..]));

        let mut buf = SseLineBuffer::default();
        buf.push_chunk(b"data: one\r", "test").unwrap();
        assert_eq!(buf.next_line(), Some(&b"data: one"[..]));
        assert_eq!(buf.next_line(), None);
        // Empty chunk between `\r` and `\n` must preserve `skip_leading_lf`.
        buf.push_chunk(b"", "test").unwrap();
        buf.push_chunk(b"\ndata: two\r", "test").unwrap();
        assert_eq!(buf.next_line(), Some(&b"data: two"[..]));
        assert_eq!(buf.next_line(), None);
        // Bare `\r` followed by another `\r` across chunks emits a blank line.
        buf.push_chunk(b"\rdata: three\n\n", "test").unwrap();
        assert_eq!(buf.next_line(), Some(&b""[..]));
        assert_eq!(buf.next_line(), Some(&b"data: three"[..]));
        assert_eq!(buf.next_line(), Some(&b""[..]));
        assert_eq!(buf.next_line(), None);

        // SseDataBuffer accepts exact MAX_MCP_MESSAGE_BYTES and rejects +1 byte.
        let mut data = SseDataBuffer::default();
        let exact = "x".repeat(MAX_MCP_MESSAGE_BYTES);
        data.push_line(&exact, "test").unwrap();
        assert!(data.push_line("", "test").is_err());
        assert_eq!(data.take().unwrap().len(), MAX_MCP_MESSAGE_BYTES);
    }

    #[tokio::test]
    async fn streamable_http_sse_resume_surfaces_oauth_401_403_and_clears_empty_id() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            // Case 1: unauthenticated 401 surfaces login hint.
            let (stream, _) = listener.accept().await.unwrap();
            let (read_half, mut write_half) = stream.into_split();
            let mut reader = BufReader::new(read_half);
            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "initialize");
            write_response(
                &mut write_half,
                "200 OK",
                Some("text/event-stream"),
                Some("session-1"),
                "id: ev-1\nretry: 0\n\n",
            )
            .await;
            let (method, headers, _) = read_request(&mut reader).await;
            assert_eq!(method, "GET");
            assert_eq!(headers["last-event-id"], "ev-1");
            write_response(&mut write_half, "401 Unauthorized", None, None, "").await;

            // Case 2: OAuth 403 surfaces challenged scopes + login hint.
            let (stream, _) = listener.accept().await.unwrap();
            let (read_half, mut write_half) = stream.into_split();
            let mut reader = BufReader::new(read_half);
            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "initialize");
            write_response(
                &mut write_half,
                "200 OK",
                Some("text/event-stream"),
                Some("session-2"),
                "id: ev-2\nretry: 0\n\n",
            )
            .await;
            let (method, headers, _) = read_request(&mut reader).await;
            assert_eq!(method, "GET");
            assert_eq!(headers["last-event-id"], "ev-2");
            write_half
                .write_all(
                    b"HTTP/1.1 403 Forbidden\r\nWWW-Authenticate: Bearer scope=\"tools:read\"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                )
                .await
                .unwrap();

            // Case 3: `id:\n\n` clears last_event_id so EOF ends immediately without resuming.
            let (stream, _) = listener.accept().await.unwrap();
            let (read_half, mut write_half) = stream.into_split();
            let mut reader = BufReader::new(read_half);
            let (_, _, message) = read_request(&mut reader).await;
            assert_eq!(message.unwrap()["method"], "initialize");
            write_response(
                &mut write_half,
                "200 OK",
                Some("text/event-stream"),
                Some("session-3"),
                "id: ev-3\n\nid:\n\n",
            )
            .await;
        });

        let endpoint = reqwest::Url::parse(&format!("http://{address}/mcp")).unwrap();
        let build_conn = |oauth_credentials| HttpConnection {
            client: reqwest::Client::builder()
                .redirect(reqwest::redirect::Policy::none())
                .build()
                .unwrap(),
            endpoint: endpoint.clone(),
            server_name: "demo-server".to_string(),
            bearer_token: None,
            oauth_credentials,
            session_id: None,
            initialized: false,
            next_request_id: 1,
            workspace_root: std::path::PathBuf::from("/tmp/test-workspace"),
        };

        let mut unauth = build_conn(None);
        let err = unauth
            .request("2025-11-25", "initialize", json!({}))
            .await
            .expect_err("401 on SSE resume must fail");
        assert!(
            err.contains("cosh-core mcp login demo-server"),
            "expected login hint on 401 SSE resume, got: {err}"
        );

        let creds: oauth::OAuthCredentials = serde_json::from_value(json!({
            "access_token": "tok-1",
            "refresh_token": null,
            "token_endpoint": format!("http://{address}/token"),
            "client_id": "cli",
            "client_secret": null,
            "resource": format!("http://{address}/mcp"),
            "endpoint": format!("http://{address}/mcp"),
            "expires_at": chrono::Utc::now().timestamp() + 3600
        }))
        .unwrap();
        let mut oauth_conn = build_conn(Some(creds));
        let err = oauth_conn
            .request("2025-11-25", "initialize", json!({}))
            .await
            .expect_err("403 on SSE resume must fail");
        assert!(
            err.contains("tools:read") && err.contains("cosh-core mcp login demo-server"),
            "expected OAuth scope + login hint on 403 SSE resume, got: {err}"
        );

        let mut cleared_id_conn = build_conn(None);
        let err = cleared_id_conn
            .request("2025-11-25", "initialize", json!({}))
            .await
            .expect_err("empty id: must clear resumability");
        assert!(
            err.contains("ended before response id 1"),
            "expected immediate EOF error without resume, got: {err}"
        );

        server.await.unwrap();
    }
}
