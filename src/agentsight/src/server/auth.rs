//! Dashboard authentication middleware and token management.
//!
//! Provides token-based API key authentication for the AgentSight dashboard.
//! On first startup a random 32-byte token is generated and persisted to a
//! local file so it survives restarts.  Requests are authenticated via:
//!
//! 1. `Authorization: Bearer <token>` header
//! 2. `?token=<token>` query parameter
//! 3. `agentsight_session` cookie (set after a successful login)
//!
//! Every credential the request carries is verified, so a stale credential in
//! one source does not veto a valid credential in another.

use std::future::{Future, Ready, ready};
use std::path::{Path, PathBuf};
use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll};

use actix_web::body::EitherBody;
use actix_web::dev::{Service, ServiceRequest, ServiceResponse, Transform};
use actix_web::{Error, HttpResponse};
use sha2::{Digest, Sha256};

use crate::config::ServerAuthConfig;

// ─── Cookie signing ─────────────────────────────────────────────────────────

/// Sign a session cookie value using a SHA-256 keyed hash.
///
/// Format: `<expires_secs>.<signature>` where
/// `signature = SHA256(token || "." || expires_secs || "." || token)`.
///
/// Note: this is a simple keyed-hash sandwich construction, not RFC 2104
/// HMAC.  It is sufficient for short-lived session cookies in a local
/// deployment context.
fn sign_cookie(token: &str, expires_secs: u64) -> String {
    let payload = format!("{token}.{expires_secs}.{token}");
    let sig = hex::encode(Sha256::digest(payload.as_bytes()));
    format!("{expires_secs}.{sig}")
}

/// Verify a signed cookie value.  Returns `true` when the signature matches
/// **and** the expiry timestamp has not passed.
fn verify_cookie(token: &str, cookie_value: &str) -> bool {
    let Some((expires_str, _sig)) = cookie_value.split_once('.') else {
        return false;
    };
    let Ok(expires_secs) = expires_str.parse::<u64>() else {
        return false;
    };

    // Check expiry (Unix seconds since epoch)
    let now_secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    if now_secs > expires_secs {
        return false;
    }

    let expected = sign_cookie(token, expires_secs);
    // Constant-time comparison to avoid timing attacks
    constant_time_eq(cookie_value.as_bytes(), expected.as_bytes())
}

fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    a.iter()
        .zip(b.iter())
        .fold(0u8, |acc, (x, y)| acc | (x ^ y))
        == 0
}

// ─── Token generation ───────────────────────────────────────────────────────

/// Generate a random 32-byte token (64 hex characters).
///
/// Mixes multiple entropy sources (system time, thread ID, PID, stack
/// address) via `DefaultHasher`, then XORs with `/dev/urandom` when
/// available.  On Linux the `/dev/urandom` path provides the real
/// cryptographic entropy; the hash-based fallback is a safety net for
/// environments where `/dev/urandom` is unavailable.
fn generate_token() -> String {
    use std::collections::hash_map::DefaultHasher;
    use std::hash::{Hash, Hasher};

    // Use multiple rounds of system entropy
    let mut token_bytes = [0u8; 32];
    for chunk in token_bytes.chunks_mut(8) {
        let mut h = DefaultHasher::new();
        // Time-based entropy
        std::time::SystemTime::now().hash(&mut h);
        // Thread ID entropy
        std::thread::current().id().hash(&mut h);
        // Process ID
        std::process::id().hash(&mut h);
        // Stack address entropy
        let stack_var = 0u64;
        (&stack_var as *const u64 as usize).hash(&mut h);
        let hash_val = h.finish();
        let len = chunk.len().min(8);
        chunk[..len].copy_from_slice(&hash_val.to_le_bytes()[..len]);
        // Small delay to ensure different timestamps
        std::thread::sleep(std::time::Duration::from_nanos(1));
    }
    // Also mix in /dev/urandom if available (read only 32 bytes — it's an infinite stream)
    if let Ok(mut file) = std::fs::File::open("/dev/urandom") {
        use std::io::Read;
        let mut random_bytes = [0u8; 32];
        if file.read_exact(&mut random_bytes).is_ok() {
            for (i, byte) in random_bytes.iter().enumerate() {
                token_bytes[i] ^= byte;
            }
        }
    }
    hex::encode(token_bytes)
}

// ─── Token file I/O ─────────────────────────────────────────────────────────

/// Default token file name (stored alongside the SQLite database).
const TOKEN_FILE_NAME: &str = ".dashboard_token";

/// Restrict the token file to its owner.
///
/// `OpenOptions::mode` is only applied when a file is created, so a token file
/// Tighten permissions on an already-opened token file descriptor to `0600`.
///
/// Using FD-based `set_permissions` (`fchmod`) avoids following symlinks or
/// racing against path replacement when repairing a pre-existing file.
#[cfg(unix)]
fn restrict_open_token_file(file: &std::fs::File, token_file: &Path) {
    use std::os::unix::fs::PermissionsExt;
    if let Err(e) = file.set_permissions(std::fs::Permissions::from_mode(0o600)) {
        log::warn!("Failed to restrict dashboard token file {token_file:?}: {e}");
    }
}

/// Open and read an existing regular token file without following symlinks.
fn read_existing_token(token_file: &Path) -> Option<String> {
    use std::io::Read;

    let mut opts = std::fs::OpenOptions::new();
    opts.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK);
    }

    let mut file = opts.open(token_file).ok()?;
    let meta = file.metadata().ok()?;
    if !meta.is_file() {
        return None;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if meta.nlink() != 1 || meta.uid() != unsafe { libc::geteuid() } {
            log::warn!(
                "Ignoring untrusted dashboard token file {token_file:?} (uid={}, nlink={})",
                meta.uid(),
                meta.nlink()
            );
            return None;
        }
    }

    let mut content = String::new();
    (&mut file).take(512).read_to_string(&mut content).ok()?;
    let trimmed = content.trim();
    if trimmed.len() >= 32 && !trimmed.chars().any(char::is_control) {
        #[cfg(unix)]
        restrict_open_token_file(&file, token_file);
        return Some(trimmed.to_string());
    }
    None
}

/// Read the token from a file, or generate and persist a new one.
fn read_or_create_token(token_file: &Path) -> String {
    if let Some(existing) = read_existing_token(token_file) {
        return existing;
    }

    // Generate new token
    let token = generate_token();

    // Persist to file
    if let Some(parent) = token_file.parent() {
        if let Err(e) = std::fs::create_dir_all(parent) {
            log::warn!("Failed to create token directory {parent:?}: {e}");
        }
    }

    // Write token with 0600 permissions without following symlinks
    #[cfg(unix)]
    {
        use std::io::Write;
        use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
        match std::fs::OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
            .open(token_file)
        {
            Ok(mut f) => match f.metadata() {
                Ok(meta)
                    if meta.is_file()
                        && meta.nlink() == 1
                        && meta.uid() == unsafe { libc::geteuid() } =>
                {
                    restrict_open_token_file(&f, token_file);
                    if let Err(e) = f.write_all(token.as_bytes()) {
                        log::warn!("Failed to write dashboard token to {token_file:?}: {e}");
                    } else {
                        log::info!("Dashboard auth token generated and saved to {token_file:?}");
                    }
                }
                _ => {
                    log::warn!("Refusing to write dashboard token to untrusted {token_file:?}");
                }
            },
            Err(e) => {
                log::warn!("Failed to create dashboard token file {token_file:?}: {e}");
            }
        }
    }

    #[cfg(not(unix))]
    {
        match std::fs::write(token_file, &token) {
            Ok(()) => {
                log::info!("Dashboard auth token generated and saved to {token_file:?}");
            }
            Err(e) => {
                log::warn!("Failed to persist dashboard token to {token_file:?}: {e}");
            }
        }
    }

    token
}

// ─── DashboardAuth ──────────────────────────────────────────────────────────

/// Holds the authentication state for the dashboard server.
#[derive(Clone, Debug)]
pub struct DashboardAuth {
    /// Whether authentication is enabled.
    pub enabled: bool,
    /// The secret token used for authentication.
    token: Option<String>,
    /// Path to the token file (for CLI queries).
    token_file: PathBuf,
}

impl DashboardAuth {
    /// Initialize authentication from configuration.
    ///
    /// The token is always read from the default token file
    /// (`<storage_base>/.dashboard_token`), or auto-generated on first run.
    pub fn init(config: &ServerAuthConfig, storage_base: &Path) -> Self {
        let token_file = storage_base.join(TOKEN_FILE_NAME);

        if !config.enabled {
            log::info!("Dashboard authentication is disabled");
            return Self {
                enabled: false,
                token: None,
                token_file,
            };
        }

        let token = read_or_create_token(&token_file);

        Self {
            enabled: true,
            token: Some(token),
            token_file,
        }
    }

    /// Return the token value (for cookie signing/verification).
    pub fn token(&self) -> Option<&str> {
        self.token.as_deref()
    }

    /// Return the path to the token file (for CLI queries).
    pub fn token_file(&self) -> &Path {
        &self.token_file
    }

    /// Verify a candidate token against the stored secret.
    pub fn verify_token(&self, candidate: &str) -> bool {
        match &self.token {
            Some(secret) => constant_time_eq(candidate.as_bytes(), secret.as_bytes()),
            None => false,
        }
    }

    /// Create a signed session cookie value.
    ///
    /// The cookie expires after `ttl_secs` seconds (default 24 h).
    pub fn create_session_cookie(&self, ttl_secs: u64) -> String {
        let expires = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs() + ttl_secs)
            .unwrap_or(0);
        match &self.token {
            Some(secret) => sign_cookie(secret, expires),
            None => String::new(),
        }
    }

    /// Verify a session cookie value.
    pub fn verify_session_cookie(&self, cookie_value: &str) -> bool {
        match &self.token {
            Some(secret) => verify_cookie(secret, cookie_value),
            None => false,
        }
    }

    /// Read the token from the file (used by CLI `dashboard` command).
    pub fn read_token_from_file(&self) -> Option<String> {
        if let Some(ref t) = self.token {
            return Some(t.clone());
        }
        std::fs::read_to_string(&self.token_file)
            .ok()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
    }
}

// ─── Exempt paths ───────────────────────────────────────────────────────────

/// Paths that do not require authentication (but still subject to localhost-only restriction).
const EXEMPT_PREFIXES: &[&str] = &[
    "/health",
    "/api/auth/login",
    "/api/auth/status",
    "/api/auth/verify",
];

/// Paths that are only accessible from localhost (loopback interface).
/// Non-loopback requests to these paths receive 403 Forbidden.
const LOCALHOST_ONLY_PREFIXES: &[&str] = &["/health", "/metrics"];

fn is_exempt(path: &str) -> bool {
    EXEMPT_PREFIXES
        .iter()
        .any(|prefix| path.starts_with(prefix))
}

fn is_localhost_only(path: &str) -> bool {
    LOCALHOST_ONLY_PREFIXES
        .iter()
        .any(|prefix| path.starts_with(prefix))
}

struct CanonicalRequestPath {
    decoded: String,
    matched: Option<String>,
}

impl CanonicalRequestPath {
    fn from_request(request: &ServiceRequest) -> Result<Self, ()> {
        let decoded = normalize_path(strict_percent_decode(request.path())?);
        let matched = request.match_pattern().map(normalize_path);
        Ok(Self { decoded, matched })
    }

    fn matches(&self, predicate: impl Fn(&str) -> bool) -> bool {
        predicate(&self.decoded) || self.matched.as_deref().is_some_and(predicate)
    }

    fn is_api(&self) -> bool {
        self.matches(|path| path == "/api" || path.starts_with("/api/"))
    }
}

fn strict_percent_decode(path: &str) -> Result<String, ()> {
    let bytes = path.as_bytes();
    let mut decoded = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        if bytes[index] != b'%' {
            decoded.push(bytes[index]);
            index += 1;
            continue;
        }
        let high = bytes.get(index + 1).and_then(|value| hex_value(*value));
        let low = bytes.get(index + 2).and_then(|value| hex_value(*value));
        let (Some(high), Some(low)) = (high, low) else {
            return Err(());
        };
        decoded.push((high << 4) | low);
        index += 3;
    }
    let decoded = String::from_utf8(decoded).map_err(|_| ())?;
    if decoded.as_bytes().windows(3).any(|window| {
        window[0] == b'%' && hex_value(window[1]).is_some() && hex_value(window[2]).is_some()
    }) {
        return Err(());
    }
    Ok(decoded)
}

fn hex_value(value: u8) -> Option<u8> {
    match value {
        b'0'..=b'9' => Some(value - b'0'),
        b'a'..=b'f' => Some(value - b'a' + 10),
        b'A'..=b'F' => Some(value - b'A' + 10),
        _ => None,
    }
}

fn normalize_path(mut path: String) -> String {
    while path.len() > 1 && path.ends_with('/') {
        path.pop();
    }
    path
}

/// Whether this request makes the root server act on the host.
///
/// Loopback is a network location, not an authorization boundary, so the
/// endpoints that put the server's privileges or credentials to work require a
/// credential of their own even from the local machine. Tokenless detail reads
/// also proxy a stored service credential and therefore require authentication.
/// That covers the kernel-policy mutations, the endpoints that rewrite
/// security-relevant server configuration, and the actions that put a stored
/// credential to work: rewriting where the server sends its LLM credential
/// (`POST /api/optimize/config`), rewriting the hookless runtime configuration
/// (`POST /api/storage/config`), killing and re-execing an agent process as
/// root (`POST /api/agent-health/{pid}/restart`), and the endpoints that spend
/// that LLM credential (`POST /api/sessions/search`,
/// `POST /api/causal-attribution`, `POST /api/reuse/judge`, and
/// `POST /api/optimize/sessions/{session}/{dimension}`). Data-plane writes
/// (labels, triage, evaluations) stay on the loopback path: they change what
/// the dashboard shows, not what the host does.
fn is_credential_required_path(method: &actix_web::http::Method, path: &str) -> bool {
    if let Some(rest) = path.strip_prefix("/api/ws-ckpt/") {
        // The HEAD probe exposes workspace availability only. The usual
        // authentication rules for reading a trajectory still apply to it.
        let mut parts = rest.split('/');
        return !(*method == actix_web::http::Method::HEAD
            && matches!(
                (parts.next(), parts.next(), parts.next(), parts.next()),
                (Some("session" | "conversation" | "{kind}"), Some(id), Some("snapshots"), None)
                    if !id.is_empty()
            ));
    }
    match *method {
        actix_web::http::Method::POST => {
            matches!(
                path,
                "/api/enforcement/bindings"
                    | "/api/tokenless/refresh"
                    | "/api/enforcement/file-bindings"
                    | "/api/enforcement/file-read-bindings"
                    | "/api/enforcement/credential-bindings"
                    | "/api/optimize/config"
                    // Rewrites the hookless runtime configuration file: the
                    // value is re-read by every maintenance pass, so this is a
                    // host mutation (0 disables the disk cap entirely), not a
                    // dashboard preference.
                    | "/api/storage/config"
                    // These endpoints spend the LLM credential stored in the
                    // optimize config (semantic search, judgment, attribution
                    // and optimization). They are not dashboard data writes:
                    // a loopback caller could otherwise run up the account's
                    // usage without ever possessing the credential.
                    | "/api/sessions/search"
                    | "/api/causal-attribution"
                    | "/api/reuse/judge"
            ) || path
                .strip_prefix("/api/optimize/sessions/")
                .is_some_and(|rest| {
                    let mut parts = rest.split('/');
                    matches!(
                        (parts.next(), parts.next(), parts.next()),
                        (Some(session), Some(dimension), None)
                            if !session.is_empty() && !dimension.is_empty()
                    )
                })
                || path
                    .strip_prefix("/api/agent-health/")
                    .and_then(|rest| rest.strip_suffix("/restart"))
                    .is_some_and(|pid| !pid.is_empty() && !pid.contains('/'))
                || ["/contain", "/review"].iter().any(|suffix| {
                    path.strip_prefix("/api/audit/cases/")
                        .and_then(|case_id| case_id.strip_suffix(suffix))
                        .is_some_and(|case_id| !case_id.is_empty() && !case_id.contains('/'))
                })
        }
        actix_web::http::Method::GET => {
            path == "/api/tokenless/records"
                || path
                    .strip_prefix("/api/tokenless/records/")
                    .is_some_and(|id| !id.is_empty() && !id.contains('/'))
        }
        actix_web::http::Method::DELETE => path
            .strip_prefix("/api/enforcement/bindings/")
            .is_some_and(|binding_id| !binding_id.is_empty() && !binding_id.contains('/')),
        _ => false,
    }
}

// ─── actix-web middleware ────────────────────────────────────────────────────

/// actix-web `Transform` that wraps every request with token authentication.
pub struct AuthMiddleware {
    auth: Arc<DashboardAuth>,
}

impl AuthMiddleware {
    pub fn new(auth: Arc<DashboardAuth>) -> Self {
        Self { auth }
    }
}

impl<S, B> Transform<S, ServiceRequest> for AuthMiddleware
where
    S: Service<ServiceRequest, Response = ServiceResponse<B>, Error = Error> + 'static,
    B: 'static,
{
    type Response = ServiceResponse<EitherBody<B>>;
    type Error = Error;
    type Transform = AuthMiddlewareService<S>;
    type InitError = ();
    type Future = Ready<Result<Self::Transform, Self::InitError>>;

    fn new_transform(&self, service: S) -> Self::Future {
        ready(Ok(AuthMiddlewareService {
            service,
            auth: self.auth.clone(),
        }))
    }
}

pub struct AuthMiddlewareService<S> {
    service: S,
    auth: Arc<DashboardAuth>,
}

impl<S, B> Service<ServiceRequest> for AuthMiddlewareService<S>
where
    S: Service<ServiceRequest, Response = ServiceResponse<B>, Error = Error> + 'static,
    B: 'static,
{
    type Response = ServiceResponse<EitherBody<B>>;
    type Error = Error;
    type Future = Pin<Box<dyn Future<Output = Result<Self::Response, Self::Error>>>>;

    fn poll_ready(&self, cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        self.service.poll_ready(cx)
    }

    fn call(&self, req: ServiceRequest) -> Self::Future {
        let path = match CanonicalRequestPath::from_request(&req) {
            Ok(path) => path,
            Err(()) => {
                let response = req.into_response(
                    HttpResponse::BadRequest()
                        .json(serde_json::json!({"error": "invalid_path", "message": "Request path encoding is invalid"}))
                        .map_into_right_body(),
                );
                return Box::pin(async move { Ok(response) });
            }
        };
        let is_loopback = req
            .peer_addr()
            .map(|addr| addr.ip().is_loopback())
            .unwrap_or(false);

        // Localhost-only endpoints: reject non-loopback requests with 403.
        if path.matches(is_localhost_only) && !is_loopback {
            let response = req.into_response(
                HttpResponse::Forbidden()
                    .json(serde_json::json!({"error": "forbidden", "message": "This endpoint is only accessible from localhost"}))
                    .map_into_right_body(),
            );
            return Box::pin(async move { Ok(response) });
        }

        // OPTIONS preflight requests: pass through to CORS middleware.
        // Without this, cross-origin preflight to non-exempt /api/* routes
        // would be 401'd before Cors can answer.
        if *req.method() == actix_web::http::Method::OPTIONS {
            let fut = self.service.call(req);
            return Box::pin(async move { fut.await.map(|res| res.map_into_left_body()) });
        }

        // Privileged mutations always require an explicit credential. Loopback is a
        // network location, not an authorization boundary: unprivileged local processes
        // must not be able to use the root server as a confused deputy.
        let tokenless_query = *req.method() == actix_web::http::Method::GET
            && req
                .app_data::<actix_web::web::Data<super::tokenless::QueryClient>>()
                .is_some()
            && path.matches(|value| {
                value == "/api/token-savings"
                    || value
                        .strip_prefix("/api/token-savings/session/")
                        .is_some_and(|id| !id.is_empty() && !id.contains('/'))
            });
        let llm_preferences = *req.method() == actix_web::http::Method::GET
            && path.matches(|value| value == "/api/preferences")
            && extract_query_param(req.query_string(), "llm").is_some_and(|value| value == "true");
        if tokenless_query
            || llm_preferences
            || path.matches(|value| is_credential_required_path(req.method(), value))
        {
            let authenticated = self.auth.enabled && is_authenticated(&self.auth, &req);
            if authenticated {
                let fut = self.service.call(req);
                return Box::pin(async move { fut.await.map(|res| res.map_into_left_body()) });
            }
            let response = req.into_response(
                HttpResponse::Unauthorized()
                    .json(serde_json::json!({"error": "unauthorized", "message": "Authentication required"}))
                    .map_into_right_body(),
            );
            return Box::pin(async move { Ok(response) });
        }

        // If auth is disabled, pass through immediately — but a disabled token
        // layer must not turn the API into a cross-origin data source for
        // visited web pages: only requests that are not browser cross-origin
        // calls keep the convenience opening. CLI tools and the dashboard's
        // own same-origin calls carry no foreign Origin.
        if !self.auth.enabled && !crate::http_origin::request_is_cross_origin(&req) {
            let fut = self.service.call(req);
            return Box::pin(async move { fut.await.map(|res| res.map_into_left_body()) });
        }

        // Localhost (loopback) requests bypass authentication — under the same
        // condition: a loopback address is not an authorization boundary for
        // web content, and browsers attach an `Origin` header to every
        // cross-origin request, so a foreign web page falls through to the
        // normal credential checks while local non-browser callers keep the
        // bypass.
        if is_loopback && !crate::http_origin::request_is_cross_origin(&req) {
            let fut = self.service.call(req);
            return Box::pin(async move { fut.await.map(|res| res.map_into_left_body()) });
        }

        // Exempt paths pass through.
        if path.matches(is_exempt) {
            let fut = self.service.call(req);
            return Box::pin(async move { fut.await.map(|res| res.map_into_left_body()) });
        }

        // Try every credential the request carries.
        let authenticated = is_authenticated(&self.auth, &req);

        if authenticated {
            let fut = self.service.call(req);
            return Box::pin(async move { fut.await.map(|res| res.map_into_left_body()) });
        }

        // Not authenticated.
        // For API paths: return 401 JSON.
        // For pages/static assets: pass through — the SPA frontend handles auth via
        // GET /api/auth/status and renders LoginPage client-side.
        if path.is_api() {
            let response = req.into_response(
                HttpResponse::Unauthorized()
                    .json(serde_json::json!({"error": "unauthorized", "message": "Authentication required"}))
                    .map_into_right_body(),
            );
            return Box::pin(async move { Ok(response) });
        }

        let fut = self.service.call(req);
        Box::pin(async move { fut.await.map(|res| res.map_into_left_body()) })
    }
}

/// Credential candidates carried by the request.
///
/// Checks in order:
/// 1. `Authorization: Bearer <token>` header
/// 2. `token` query parameter
/// 3. `agentsight_session` cookie
///
/// Every non-empty source is offered, so a stale credential in one source
/// cannot veto a valid credential in another.
fn credential_candidates(req: &ServiceRequest) -> Vec<String> {
    let mut candidates = Vec::with_capacity(3);

    // 1. Authorization header
    if let Some(auth_header) = req.headers().get("Authorization") {
        if let Ok(value) = auth_header.to_str() {
            if let Some(token) = value.strip_prefix("Bearer ") {
                let trimmed = token.trim();
                if !trimmed.is_empty() {
                    candidates.push(trimmed.to_string());
                }
            }
        }
    }

    // 2. Query parameter
    let query_string = req.query_string();
    if let Some(token_param) = extract_query_param(query_string, "token") {
        if !token_param.is_empty() {
            candidates.push(token_param);
        }
    }

    // 3. Session cookie
    if let Some(cookie) = req.cookie("agentsight_session") {
        let value = cookie.value();
        if !value.is_empty() {
            candidates.push(value.to_string());
        }
    }

    candidates
}

/// Whether the request carries any verifiable credential.
///
/// Every candidate is verified as a raw token and as a session cookie: a stale
/// credential in one source must not veto a valid credential in another.
fn is_authenticated(auth: &DashboardAuth, req: &ServiceRequest) -> bool {
    credential_candidates(req)
        .iter()
        .any(|candidate| auth.verify_token(candidate) || auth.verify_session_cookie(candidate))
}

/// Extract a query parameter value from a query string without full parsing.
fn extract_query_param(query: &str, key: &str) -> Option<String> {
    for part in query.split('&') {
        let Some((raw_key, raw_value)) = part.split_once('=') else {
            continue;
        };
        if percent_decode(raw_key) == key {
            return Some(percent_decode(raw_value));
        }
    }
    None
}

/// Minimal percent-decoding for query components (handles `%XX` sequences).
fn percent_decode(input: &str) -> String {
    let mut out = Vec::with_capacity(input.len());
    let bytes = input.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let Ok(byte) =
                u8::from_str_radix(std::str::from_utf8(&bytes[i + 1..i + 3]).unwrap_or(""), 16)
            {
                out.push(byte);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

// ─── hex encoding (avoid extra dependency) ──────────────────────────────────

mod hex {
    pub fn encode(bytes: impl AsRef<[u8]>) -> String {
        bytes.as_ref().iter().map(|b| format!("{b:02x}")).collect()
    }
}

// ─── Tests ──────────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sign_and_verify_cookie_roundtrip() {
        let token = "test-token-abc123";
        let ttl = 3600u64;
        let cookie = sign_cookie(
            token,
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_secs()
                + ttl,
        );
        assert!(verify_cookie(token, &cookie));
    }

    #[test]
    fn expired_cookie_fails_verification() {
        let token = "test-token-abc123";
        // Already expired (1 second in the past)
        let cookie = sign_cookie(token, 1);
        assert!(!verify_cookie(token, &cookie));
    }

    #[test]
    fn wrong_token_fails_cookie_verification() {
        let token = "correct-token";
        let wrong = "wrong-token";
        let cookie = sign_cookie(
            token,
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_secs()
                + 3600,
        );
        assert!(!verify_cookie(wrong, &cookie));
    }

    #[test]
    fn malformed_cookie_fails_verification() {
        let token = "test-token";
        assert!(!verify_cookie(token, ""));
        assert!(!verify_cookie(token, "not-a-number.signature"));
        assert!(!verify_cookie(token, "abc"));
    }

    #[test]
    fn generate_token_produces_64_hex_chars() {
        let token = generate_token();
        assert_eq!(token.len(), 64, "token should be 64 hex characters");
        assert!(token.chars().all(|c| c.is_ascii_hexdigit()));
    }

    #[test]
    fn constant_time_eq_works() {
        assert!(constant_time_eq(b"hello", b"hello"));
        assert!(!constant_time_eq(b"hello", b"world"));
        assert!(!constant_time_eq(b"short", b"longer"));
    }

    #[test]
    fn exempt_paths_are_recognized() {
        assert!(is_exempt("/health"));
        assert!(is_exempt("/health/"));
        assert!(!is_exempt("/metrics")); // requires auth — contains token stats
        assert!(is_exempt("/api/auth/login"));
        assert!(is_exempt("/api/auth/status"));
        assert!(is_exempt("/api/auth/verify"));
        assert!(!is_exempt("/api/sessions"));
        assert!(!is_exempt("/api/interruptions"));
        assert!(!is_exempt("/"));
    }

    #[test]
    fn localhost_only_paths_are_recognized() {
        assert!(is_localhost_only("/health"));
        assert!(is_localhost_only("/health/"));
        assert!(is_localhost_only("/metrics"));
        assert!(is_localhost_only("/metrics?foo=bar"));
        assert!(!is_localhost_only("/api/sessions"));
        assert!(!is_localhost_only("/api/auth/login"));
        assert!(!is_localhost_only("/"));
    }

    #[test]
    fn extract_query_param_parses_correctly() {
        assert_eq!(
            extract_query_param("foo=bar&token=abc123&baz=qux", "token"),
            Some("abc123".to_string())
        );
        assert_eq!(
            extract_query_param("token=hello", "token"),
            Some("hello".to_string())
        );
        assert_eq!(
            extract_query_param("%6clm=true", "llm"),
            Some("true".to_string())
        );
        assert_eq!(
            extract_query_param("%6C%6Cm=true", "llm"),
            Some("true".to_string())
        );
        assert_eq!(extract_query_param("foo=bar", "token"), None);
    }

    #[test]
    fn percent_decode_handles_simple_cases() {
        assert_eq!(percent_decode("hello%20world"), "hello world");
        assert_eq!(percent_decode("abc"), "abc");
        assert_eq!(percent_decode("%41%42%43"), "ABC");
    }

    #[test]
    fn dashboard_auth_disabled_passes_through() {
        let config = ServerAuthConfig { enabled: false };
        let auth = DashboardAuth::init(&config, Path::new("/tmp"));
        assert!(!auth.enabled);
        assert!(auth.token().is_none());
    }

    #[test]
    fn dashboard_auth_token_file_path() {
        let config = ServerAuthConfig { enabled: true };
        let auth = DashboardAuth::init(&config, Path::new("/var/log/sysak/.agentsight"));
        assert_eq!(
            auth.token_file(),
            Path::new("/var/log/sysak/.agentsight/.dashboard_token")
        );
    }

    #[test]
    fn dashboard_auth_create_and_verify_session_cookie() {
        let config = ServerAuthConfig { enabled: true };
        let dir = std::env::temp_dir().join("auth_test_cookie");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let auth = DashboardAuth::init(&config, &dir);
        let cookie = auth.create_session_cookie(3600);
        assert!(!cookie.is_empty());
        assert!(auth.verify_session_cookie(&cookie));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn dashboard_auth_session_cookie_different_storage_fails() {
        let dir1 = std::env::temp_dir().join("auth_test_cookie_a");
        let dir2 = std::env::temp_dir().join("auth_test_cookie_b");
        let _ = std::fs::remove_dir_all(&dir1);
        let _ = std::fs::remove_dir_all(&dir2);
        std::fs::create_dir_all(&dir1).ok();
        std::fs::create_dir_all(&dir2).ok();
        let config = ServerAuthConfig { enabled: true };
        let auth1 = DashboardAuth::init(&config, &dir1);
        let auth2 = DashboardAuth::init(&config, &dir2);
        let cookie = auth1.create_session_cookie(3600);
        // Different storage dirs → different tokens → cookie should fail
        assert!(!auth2.verify_session_cookie(&cookie));
        let _ = std::fs::remove_dir_all(&dir1);
        let _ = std::fs::remove_dir_all(&dir2);
    }

    #[test]
    fn dashboard_auth_disabled_returns_empty_cookie() {
        let config = ServerAuthConfig { enabled: false };
        let auth = DashboardAuth::init(&config, Path::new("/tmp"));
        let cookie = auth.create_session_cookie(3600);
        assert!(cookie.is_empty());
        assert!(!auth.verify_session_cookie("anything"));
    }

    #[test]
    fn dashboard_auth_verify_token_when_disabled_returns_false() {
        let config = ServerAuthConfig { enabled: false };
        let auth = DashboardAuth::init(&config, Path::new("/tmp"));
        assert!(!auth.verify_token("any-token"));
    }

    #[test]
    fn read_or_create_token_creates_file_when_missing() {
        let dir = std::env::temp_dir().join("auth_test_create_missing");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let token_file = dir.join(".dashboard_token");
        assert!(!token_file.exists());
        let token = read_or_create_token(&token_file);
        assert_eq!(token.len(), 64);
        assert!(token.chars().all(|c| c.is_ascii_hexdigit()));
        assert!(token_file.exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn read_or_create_token_reads_existing_file() {
        let dir = std::env::temp_dir().join("auth_test_read_existing");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let token_file = dir.join(".dashboard_token");
        std::fs::write(&token_file, "existing-token-value-1234567890abcdef").ok();
        let token = read_or_create_token(&token_file);
        assert_eq!(token, "existing-token-value-1234567890abcdef");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn read_or_create_token_regenerates_when_too_short() {
        let dir = std::env::temp_dir().join("auth_test_short");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let token_file = dir.join(".dashboard_token");
        std::fs::write(&token_file, "short").ok();
        let token = read_or_create_token(&token_file);
        assert_eq!(token.len(), 64);
        assert_ne!(token, "short");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `OpenOptions::mode` only applies when the file is created, so a token
    /// file that already exists with a wider mode used to keep it even though
    /// the user guide documents this credential file as root-only.
    #[cfg(unix)]
    #[test]
    fn read_or_create_token_repairs_the_mode_of_an_existing_file() {
        use std::os::unix::fs::PermissionsExt;

        let dir = std::env::temp_dir().join("auth_test_repair_existing");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let token_file = dir.join(".dashboard_token");
        let existing = "existing-token-value-1234567890abcdef";
        std::fs::write(&token_file, existing).ok();
        std::fs::set_permissions(&token_file, std::fs::Permissions::from_mode(0o644)).ok();

        let token = read_or_create_token(&token_file);
        assert_eq!(token, existing);
        let mode = std::fs::metadata(&token_file).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The regeneration path rewrites an existing file, and `mode(0o600)` is
    /// ignored for an existing file: the rewrite used to leave the old mode.
    #[cfg(unix)]
    #[test]
    fn read_or_create_token_tightens_an_existing_loose_file() {
        use std::os::unix::fs::PermissionsExt;

        let dir = std::env::temp_dir().join("auth_test_tighten_rewrite");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let token_file = dir.join(".dashboard_token");
        std::fs::write(&token_file, "short").ok();
        std::fs::set_permissions(&token_file, std::fs::Permissions::from_mode(0o644)).ok();

        let token = read_or_create_token(&token_file);
        assert_eq!(token.len(), 64);
        let mode = std::fs::metadata(&token_file).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn dashboard_auth_read_token_from_file_reads_persisted() {
        let dir = std::env::temp_dir().join("auth_test_read_persisted");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let config = ServerAuthConfig { enabled: true };
        let auth = DashboardAuth::init(&config, &dir);
        let token = auth.read_token_from_file();
        assert!(token.is_some());
        assert_eq!(token.as_ref().map(|t| t.len()), Some(64));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn dashboard_auth_init_auto_generates_token_file() {
        let dir = std::env::temp_dir().join("auth_test_auto_gen");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let config = ServerAuthConfig { enabled: true };
        let auth = DashboardAuth::init(&config, &dir);
        assert!(auth.enabled);
        assert!(auth.token().is_some());
        assert!(dir.join(".dashboard_token").exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn hex_encode_produces_correct_output() {
        assert_eq!(hex::encode([0u8, 1, 2, 255]), "000102ff");
        assert_eq!(hex::encode(b"\x00"), "00");
        assert_eq!(hex::encode([] as [u8; 0]), "");
    }

    // ─── Middleware integration tests ──────────────────────────────────────────

    #[actix_web::test]
    async fn middleware_passes_through_when_disabled() {
        let auth = Arc::new(DashboardAuth::init(
            &ServerAuthConfig { enabled: false },
            Path::new("/tmp"),
        ));
        let app = actix_web::test::init_service(
            actix_web::App::new().wrap(AuthMiddleware::new(auth)).route(
                "/api/test",
                actix_web::web::get().to(|| async { HttpResponse::Ok().body("ok") }),
            ),
        )
        .await;
        let req = actix_web::test::TestRequest::get()
            .uri("/api/test")
            .to_request();
        let resp = actix_web::test::call_service(&app, req).await;
        assert_eq!(resp.status(), 200);
    }

    #[actix_web::test]
    async fn middleware_requires_auth_for_loopback_enforcement_mutations() {
        use std::net::{IpAddr, Ipv4Addr, SocketAddr};

        let dir = std::env::temp_dir().join("auth_mw_enforcement_loopback");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let auth = Arc::new(DashboardAuth::init(
            &ServerAuthConfig { enabled: true },
            &dir,
        ));
        let token = auth.token().unwrap_or("").to_string();
        let app = actix_web::test::init_service(
            actix_web::App::new()
                .wrap(AuthMiddleware::new(auth))
                .route(
                    "/api/enforcement/file-bindings",
                    actix_web::web::post().to(|| async { HttpResponse::Ok().finish() }),
                )
                .route(
                    "/api/enforcement/file-read-bindings",
                    actix_web::web::post().to(|| async { HttpResponse::Ok().finish() }),
                )
                .route(
                    "/api/enforcement/bindings/{binding_id}",
                    actix_web::web::delete().to(|| async { HttpResponse::Ok().finish() }),
                ),
        )
        .await;
        let loopback = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345);

        let unauthenticated_apply = actix_web::test::TestRequest::post()
            .uri("/api/enforcement/file-bindings")
            .peer_addr(loopback)
            .to_request();
        let response = actix_web::test::call_service(&app, unauthenticated_apply).await;
        assert_eq!(response.status(), 401);

        let unauthenticated_read_apply = actix_web::test::TestRequest::post()
            .uri("/api/enforcement/file-read-bindings")
            .peer_addr(loopback)
            .to_request();
        let response = actix_web::test::call_service(&app, unauthenticated_read_apply).await;
        assert_eq!(response.status(), 401);

        let unauthenticated_detach = actix_web::test::TestRequest::delete()
            .uri("/api/enforcement/bindings/00000000-0000-0000-0000-000000000001")
            .peer_addr(loopback)
            .to_request();
        let response = actix_web::test::call_service(&app, unauthenticated_detach).await;
        assert_eq!(response.status(), 401);

        let authenticated_apply = actix_web::test::TestRequest::post()
            .uri("/api/enforcement/file-bindings")
            .peer_addr(loopback)
            .insert_header(("Authorization", format!("Bearer {token}")))
            .to_request();
        let response = actix_web::test::call_service(&app, authenticated_apply).await;
        assert_eq!(response.status(), 200);

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[actix_web::test]
    async fn middleware_rejects_enforcement_mutations_when_auth_is_disabled() {
        use std::net::{IpAddr, Ipv4Addr, SocketAddr};

        let auth = Arc::new(DashboardAuth::init(
            &ServerAuthConfig { enabled: false },
            Path::new("/tmp"),
        ));
        let app = actix_web::test::init_service(
            actix_web::App::new().wrap(AuthMiddleware::new(auth)).route(
                "/api/enforcement/bindings",
                actix_web::web::post().to(|| async { HttpResponse::Ok().finish() }),
            ),
        )
        .await;
        let request = actix_web::test::TestRequest::post()
            .uri("/api/enforcement/bindings")
            .peer_addr(SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345))
            .to_request();

        let response = actix_web::test::call_service(&app, request).await;
        assert_eq!(response.status(), 401);
    }

    #[actix_web::test]
    async fn middleware_rejects_cross_origin_loopback_enforcement_mutation() {
        use std::net::{IpAddr, Ipv4Addr, SocketAddr};

        let dir = std::env::temp_dir().join("auth_mw_enforcement_origin");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let auth = Arc::new(DashboardAuth::init(
            &ServerAuthConfig { enabled: true },
            &dir,
        ));
        let app = actix_web::test::init_service(
            actix_web::App::new().wrap(AuthMiddleware::new(auth)).route(
                "/api/enforcement/file-bindings",
                actix_web::web::post().to(|| async { HttpResponse::Ok().finish() }),
            ),
        )
        .await;
        let request = actix_web::test::TestRequest::post()
            .uri("/api/enforcement/file-bindings")
            .peer_addr(SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345))
            .insert_header(("Origin", "https://attacker.example"))
            .to_request();

        let response = actix_web::test::call_service(&app, request).await;
        assert_eq!(response.status(), 401);

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[actix_web::test]
    async fn middleware_loopback_bypass_requires_a_same_origin_caller() {
        use std::net::{IpAddr, Ipv4Addr, SocketAddr};

        let dir = std::env::temp_dir().join("auth_mw_loopback_origin");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let auth = Arc::new(DashboardAuth::init(
            &ServerAuthConfig { enabled: true },
            &dir,
        ));
        let app = actix_web::test::init_service(
            actix_web::App::new().wrap(AuthMiddleware::new(auth)).route(
                "/api/sessions",
                actix_web::web::get().to(|| async { HttpResponse::Ok().body("ok") }),
            ),
        )
        .await;
        let loopback = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345);

        // A browser cross-origin call from a visited web page: the loopback
        // bypass must not apply, and without a token the request is refused.
        let foreign = actix_web::test::TestRequest::get()
            .uri("/api/sessions")
            .insert_header(("Host", "127.0.0.1:7396"))
            .insert_header(("Origin", "https://attacker.example"))
            .peer_addr(loopback)
            .to_request();
        let response = actix_web::test::call_service(&app, foreign).await;
        assert_eq!(
            response.status(),
            401,
            "a foreign web page must not keep the loopback bypass"
        );

        // The dashboard's own same-origin call keeps the bypass.
        let same_origin = actix_web::test::TestRequest::get()
            .uri("/api/sessions")
            .insert_header(("Host", "127.0.0.1:7396"))
            .insert_header(("Origin", "http://127.0.0.1:7396"))
            .peer_addr(loopback)
            .to_request();
        let response = actix_web::test::call_service(&app, same_origin).await;
        assert_eq!(
            response.status(),
            200,
            "a same-origin dashboard call keeps the loopback bypass"
        );

        // Local non-browser callers (no Origin header) keep the bypass.
        let local = actix_web::test::TestRequest::get()
            .uri("/api/sessions")
            .peer_addr(loopback)
            .to_request();
        let response = actix_web::test::call_service(&app, local).await;
        assert_eq!(
            response.status(),
            200,
            "a local non-browser caller keeps the loopback bypass"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[actix_web::test]
    async fn middleware_disabled_auth_still_refuses_cross_origin_browsers() {
        use std::net::{IpAddr, Ipv4Addr, SocketAddr};

        let auth = Arc::new(DashboardAuth::init(
            &ServerAuthConfig { enabled: false },
            Path::new("/tmp"),
        ));
        let app = actix_web::test::init_service(
            actix_web::App::new().wrap(AuthMiddleware::new(auth)).route(
                "/api/sessions",
                actix_web::web::get().to(|| async { HttpResponse::Ok().body("ok") }),
            ),
        )
        .await;

        // Auth disabled: a local non-browser caller still passes.
        let local = actix_web::test::TestRequest::get()
            .uri("/api/sessions")
            .peer_addr(SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345))
            .to_request();
        let response = actix_web::test::call_service(&app, local).await;
        assert_eq!(response.status(), 200);

        // Auth disabled: a foreign web page is still refused — disabling the
        // token layer must not turn the API into a cross-origin data source.
        let foreign = actix_web::test::TestRequest::get()
            .uri("/api/sessions")
            .insert_header(("Host", "127.0.0.1:7396"))
            .insert_header(("Origin", "https://attacker.example"))
            .peer_addr(SocketAddr::new(
                IpAddr::V4(Ipv4Addr::new(192, 168, 1, 100)),
                12345,
            ))
            .to_request();
        let response = actix_web::test::call_service(&app, foreign).await;
        assert_eq!(response.status(), 401);
    }

    #[actix_web::test]
    async fn middleware_passes_exempt_paths_without_token() {
        let dir = std::env::temp_dir().join("auth_mw_exempt");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let auth = Arc::new(DashboardAuth::init(
            &ServerAuthConfig { enabled: true },
            &dir,
        ));
        let app = actix_web::test::init_service(
            actix_web::App::new()
                .wrap(AuthMiddleware::new(auth))
                .route(
                    "/api/auth/login",
                    actix_web::web::post().to(|| async { HttpResponse::Ok().body("ok") }),
                )
                .route(
                    "/api/auth/status",
                    actix_web::web::get().to(|| async { HttpResponse::Ok().body("ok") }),
                ),
        )
        .await;
        // GET exempt paths (NOT localhost-only)
        for uri in &["/api/auth/status"] {
            let req = actix_web::test::TestRequest::get().uri(uri).to_request();
            let resp = actix_web::test::call_service(&app, req).await;
            assert_eq!(resp.status(), 200, "exempt path {uri} should pass");
        }
        // POST exempt path
        let req = actix_web::test::TestRequest::post()
            .uri("/api/auth/login")
            .to_request();
        let resp = actix_web::test::call_service(&app, req).await;
        assert_eq!(
            resp.status(),
            200,
            "exempt path /api/auth/login should pass"
        );
    }

    #[actix_web::test]
    async fn middleware_blocks_localhost_only_from_remote() {
        use std::net::{IpAddr, Ipv4Addr, SocketAddr};

        let dir = std::env::temp_dir().join("auth_mw_localhost_only");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let auth = Arc::new(DashboardAuth::init(
            &ServerAuthConfig { enabled: true },
            &dir,
        ));
        let app = actix_web::test::init_service(
            actix_web::App::new()
                .wrap(AuthMiddleware::new(auth))
                .route(
                    "/health",
                    actix_web::web::get().to(|| async { HttpResponse::Ok().body("ok") }),
                )
                .route(
                    "/metrics",
                    actix_web::web::get().to(|| async { HttpResponse::Ok().body("ok") }),
                ),
        )
        .await;

        let remote_addr = SocketAddr::new(IpAddr::V4(Ipv4Addr::new(192, 168, 1, 100)), 12345);
        let loopback_addr = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 12345);

        // Remote request to /health should be blocked (403)
        let req = actix_web::test::TestRequest::get()
            .uri("/health")
            .peer_addr(remote_addr)
            .to_request();
        let resp = actix_web::test::call_service(&app, req).await;
        assert_eq!(
            resp.status(),
            403,
            "/health should be forbidden from remote"
        );

        // Remote request to /metrics should be blocked (403)
        let req = actix_web::test::TestRequest::get()
            .uri("/metrics")
            .peer_addr(remote_addr)
            .to_request();
        let resp = actix_web::test::call_service(&app, req).await;
        assert_eq!(
            resp.status(),
            403,
            "/metrics should be forbidden from remote"
        );

        // Loopback request to /health should pass
        let req = actix_web::test::TestRequest::get()
            .uri("/health")
            .peer_addr(loopback_addr)
            .to_request();
        let resp = actix_web::test::call_service(&app, req).await;
        assert_eq!(resp.status(), 200, "/health should pass from loopback");

        // Loopback request to /metrics should pass
        let req = actix_web::test::TestRequest::get()
            .uri("/metrics")
            .peer_addr(loopback_addr)
            .to_request();
        let resp = actix_web::test::call_service(&app, req).await;
        assert_eq!(resp.status(), 200, "/metrics should pass from loopback");
    }

    #[actix_web::test]
    async fn middleware_passes_options_preflight_without_token() {
        use std::net::{IpAddr, Ipv4Addr, SocketAddr};

        let dir = std::env::temp_dir().join("auth_mw_options");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let auth = Arc::new(DashboardAuth::init(
            &ServerAuthConfig { enabled: true },
            &dir,
        ));
        let app = actix_web::test::init_service(
            actix_web::App::new().wrap(AuthMiddleware::new(auth)).route(
                "/api/sessions",
                actix_web::web::get().to(|| async { HttpResponse::Ok().body("ok") }),
            ),
        )
        .await;

        let remote_addr = SocketAddr::new(IpAddr::V4(Ipv4Addr::new(192, 168, 1, 100)), 12345);

        // GET to protected API from remote should be 401
        let req = actix_web::test::TestRequest::get()
            .uri("/api/sessions")
            .peer_addr(remote_addr)
            .to_request();
        let resp = actix_web::test::call_service(&app, req).await;
        assert_eq!(resp.status(), 401);

        // OPTIONS preflight to the same API should NOT be 401'd by auth middleware.
        // (404 is expected here — no OPTIONS route registered; in production the
        // CORS middleware handles OPTIONS. The key assertion is: not 401.)
        let req = actix_web::test::TestRequest::default()
            .method(actix_web::http::Method::OPTIONS)
            .uri("/api/sessions")
            .peer_addr(remote_addr)
            .to_request();
        let resp = actix_web::test::call_service(&app, req).await;
        assert_ne!(
            resp.status(),
            401,
            "OPTIONS preflight should not be blocked by auth middleware"
        );
    }

    #[actix_web::test]
    async fn middleware_returns_401_for_protected_api_without_token() {
        let dir = std::env::temp_dir().join("auth_mw_401");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let auth = Arc::new(DashboardAuth::init(
            &ServerAuthConfig { enabled: true },
            &dir,
        ));
        let app = actix_web::test::init_service(
            actix_web::App::new().wrap(AuthMiddleware::new(auth)).route(
                "/api/sessions",
                actix_web::web::get().to(|| async { HttpResponse::Ok().body("ok") }),
            ),
        )
        .await;
        let req = actix_web::test::TestRequest::get()
            .uri("/api/sessions")
            .to_request();
        let resp = actix_web::test::call_service(&app, req).await;
        assert_eq!(resp.status(), 401);
    }

    #[actix_web::test]
    async fn middleware_allows_valid_bearer_token() {
        let dir = std::env::temp_dir().join("auth_mw_bearer");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let auth = Arc::new(DashboardAuth::init(
            &ServerAuthConfig { enabled: true },
            &dir,
        ));
        let token = auth.token().unwrap_or("").to_string();
        let app = actix_web::test::init_service(
            actix_web::App::new().wrap(AuthMiddleware::new(auth)).route(
                "/api/sessions",
                actix_web::web::get().to(|| async { HttpResponse::Ok().body("ok") }),
            ),
        )
        .await;
        let req = actix_web::test::TestRequest::get()
            .uri("/api/sessions")
            .insert_header(("Authorization", format!("Bearer {token}")))
            .to_request();
        let resp = actix_web::test::call_service(&app, req).await;
        assert_eq!(resp.status(), 200);
    }

    #[actix_web::test]
    async fn middleware_allows_valid_query_token() {
        let dir = std::env::temp_dir().join("auth_mw_query");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let auth = Arc::new(DashboardAuth::init(
            &ServerAuthConfig { enabled: true },
            &dir,
        ));
        let token = auth.token().unwrap_or("").to_string();
        let app = actix_web::test::init_service(
            actix_web::App::new().wrap(AuthMiddleware::new(auth)).route(
                "/api/sessions",
                actix_web::web::get().to(|| async { HttpResponse::Ok().body("ok") }),
            ),
        )
        .await;
        let req = actix_web::test::TestRequest::get()
            .uri(&format!("/api/sessions?token={token}"))
            .to_request();
        let resp = actix_web::test::call_service(&app, req).await;
        assert_eq!(resp.status(), 200);
    }

    #[actix_web::test]
    async fn middleware_allows_valid_session_cookie() {
        let dir = std::env::temp_dir().join("auth_mw_cookie");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let auth = Arc::new(DashboardAuth::init(
            &ServerAuthConfig { enabled: true },
            &dir,
        ));
        let cookie_value = auth.create_session_cookie(3600);
        let app = actix_web::test::init_service(
            actix_web::App::new().wrap(AuthMiddleware::new(auth)).route(
                "/api/sessions",
                actix_web::web::get().to(|| async { HttpResponse::Ok().body("ok") }),
            ),
        )
        .await;
        let req = actix_web::test::TestRequest::get()
            .uri("/api/sessions")
            .cookie(actix_web::cookie::Cookie::new(
                "agentsight_session",
                cookie_value,
            ))
            .to_request();
        let resp = actix_web::test::call_service(&app, req).await;
        assert_eq!(resp.status(), 200);
    }

    #[actix_web::test]
    async fn middleware_accepts_a_valid_cookie_when_the_bearer_is_stale() {
        use std::net::{IpAddr, Ipv4Addr, SocketAddr};

        let dir = std::env::temp_dir().join("auth_mw_stale_bearer");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let auth = Arc::new(DashboardAuth::init(
            &ServerAuthConfig { enabled: true },
            &dir,
        ));
        let cookie_value = auth.create_session_cookie(3600);
        let app = actix_web::test::init_service(
            actix_web::App::new().wrap(AuthMiddleware::new(auth)).route(
                "/api/sessions",
                actix_web::web::get().to(|| async { HttpResponse::Ok().body("ok") }),
            ),
        )
        .await;
        let req = actix_web::test::TestRequest::get()
            .uri("/api/sessions")
            .peer_addr(SocketAddr::new(
                IpAddr::V4(Ipv4Addr::new(192, 0, 2, 10)),
                12345,
            ))
            .insert_header(("Authorization", "Bearer stale-token"))
            .cookie(actix_web::cookie::Cookie::new(
                "agentsight_session",
                cookie_value,
            ))
            .to_request();

        let resp = actix_web::test::call_service(&app, req).await;
        assert_eq!(
            resp.status(),
            200,
            "a valid session cookie must not be vetoed by a stale bearer"
        );
    }

    #[actix_web::test]
    async fn middleware_rejects_invalid_bearer_token() {
        let dir = std::env::temp_dir().join("auth_mw_reject");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let auth = Arc::new(DashboardAuth::init(
            &ServerAuthConfig { enabled: true },
            &dir,
        ));
        let app = actix_web::test::init_service(
            actix_web::App::new().wrap(AuthMiddleware::new(auth)).route(
                "/api/sessions",
                actix_web::web::get().to(|| async { HttpResponse::Ok().body("ok") }),
            ),
        )
        .await;
        let req = actix_web::test::TestRequest::get()
            .uri("/api/sessions")
            .insert_header(("Authorization", "Bearer wrong-token"))
            .to_request();
        let resp = actix_web::test::call_service(&app, req).await;
        assert_eq!(resp.status(), 401);
    }

    #[actix_web::test]
    async fn middleware_passes_through_non_api_paths_without_token() {
        let dir = std::env::temp_dir().join("auth_mw_nonapi");
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).ok();
        let auth = Arc::new(DashboardAuth::init(
            &ServerAuthConfig { enabled: true },
            &dir,
        ));
        let app = actix_web::test::init_service(
            actix_web::App::new().wrap(AuthMiddleware::new(auth)).route(
                "/",
                actix_web::web::get().to(|| async { HttpResponse::Ok().body("index") }),
            ),
        )
        .await;
        let req = actix_web::test::TestRequest::get().uri("/").to_request();
        let resp = actix_web::test::call_service(&app, req).await;
        // Non-API paths should pass through (SPA handles auth client-side)
        assert_eq!(resp.status(), 200);
    }

    // ─── credential_candidates unit tests ────────────────────────────────────

    #[actix_web::test]
    async fn credential_candidates_read_the_bearer_header() {
        let req = actix_web::test::TestRequest::get()
            .uri("/api/test")
            .insert_header(("Authorization", "Bearer abc123"))
            .to_srv_request();
        assert_eq!(credential_candidates(&req), vec!["abc123".to_string()]);
    }

    #[actix_web::test]
    async fn credential_candidates_read_the_query_param() {
        let req = actix_web::test::TestRequest::get()
            .uri("/api/test?token=query-tok")
            .to_srv_request();
        assert_eq!(credential_candidates(&req), vec!["query-tok".to_string()]);
    }

    #[actix_web::test]
    async fn credential_candidates_read_the_cookie() {
        let req = actix_web::test::TestRequest::get()
            .uri("/api/test")
            .cookie(actix_web::cookie::Cookie::new(
                "agentsight_session",
                "cookie-val",
            ))
            .to_srv_request();
        assert_eq!(credential_candidates(&req), vec!["cookie-val".to_string()]);
    }

    #[actix_web::test]
    async fn credential_candidates_keep_the_documented_order() {
        let req = actix_web::test::TestRequest::get()
            .uri("/api/test?token=query-tok")
            .insert_header(("Authorization", "Bearer bearer-tok"))
            .cookie(actix_web::cookie::Cookie::new(
                "agentsight_session",
                "cookie-val",
            ))
            .to_srv_request();
        assert_eq!(
            credential_candidates(&req),
            vec![
                "bearer-tok".to_string(),
                "query-tok".to_string(),
                "cookie-val".to_string()
            ]
        );
    }

    #[actix_web::test]
    async fn credential_candidates_skip_empty_sources() {
        let req = actix_web::test::TestRequest::get()
            .uri("/api/test")
            .to_srv_request();
        assert!(credential_candidates(&req).is_empty());
    }

    #[cfg(unix)]
    #[test]
    fn read_or_create_token_refuses_symlinks_without_hijack_or_chmod() {
        use std::os::unix::fs::{PermissionsExt, symlink};

        let dir = tempfile::tempdir().unwrap();
        let victim = dir.path().join("victim");
        let decoy = "known-attacker-controlled-token-0123456789abcdef";
        std::fs::write(&victim, decoy).unwrap();
        std::fs::set_permissions(&victim, std::fs::Permissions::from_mode(0o644)).unwrap();

        let link = dir.path().join(".dashboard_token");
        symlink(&victim, &link).unwrap();

        let token = read_or_create_token(&link);
        assert_ne!(token, decoy, "symlink target must not be adopted as token");
        assert_eq!(std::fs::read_to_string(&victim).unwrap(), decoy);
        assert_eq!(
            std::fs::metadata(&victim).unwrap().permissions().mode() & 0o777,
            0o644,
            "symlink target permissions must not be modified"
        );

        let dangling_target = dir.path().join("nonexistent-target");
        let dangling_link = dir.path().join(".dangling_token");
        symlink(&dangling_target, &dangling_link).unwrap();
        let _ = read_or_create_token(&dangling_link);
        assert!(
            !dangling_target.exists(),
            "dangling symlink target must not be created"
        );
    }
}

#[cfg(test)]
#[path = "auth_path_tests.rs"]
mod path_tests;
