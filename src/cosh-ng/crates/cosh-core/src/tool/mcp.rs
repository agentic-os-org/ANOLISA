//! Minimal stdio MCP client support for dynamically discovered agent tools.

mod http;
mod oauth;
#[cfg(test)]
mod stdio_tests;
pub(crate) mod trust;

use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::Path;
use std::sync::atomic::AtomicBool;
use std::sync::Arc;

use async_trait::async_trait;
use serde::Serialize;
use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{ChildStdin, ChildStdout, Command};
use tokio::sync::Mutex;
use tokio::time::{sleep, timeout, timeout_at, Duration, Instant};

use crate::cli::{McpArgs, McpCommand};
use crate::config::{expand_env_vars, CoreConfig, McpServerConfig};
use crate::process::ProcessGroupGuard;
use crate::state::{self, MCP_SERVERS_STATE};

use super::{Tool, ToolContext, ToolKind, ToolRegistry, ToolResult};
use trust::StdioLaunch;

const CLIENT_NAME: &str = "cosh-ng";
const CLIENT_VERSION: &str = env!("CARGO_PKG_VERSION");
const MCP_PROTOCOL_VERSION: &str = "2025-11-25";
pub(super) const HTTP_MCP_PROTOCOL_VERSION: &str = MCP_PROTOCOL_VERSION;
const MCP_COMPATIBLE_PROTOCOL_VERSIONS: &[&str] = &["2025-06-18", "2025-03-26", "2024-11-05"];
pub(super) const MAX_TOOL_NAME_LEN: usize = 64;
const MAX_TOOL_OUTPUT_BYTES: usize = 64 * 1024;
const MAX_MCP_MESSAGE_BYTES: usize = 1024 * 1024;
const MAX_TOOL_LIST_PAGES: usize = 100;
const MAX_DISCOVERED_TOOLS: usize = 1_000;
const MAX_DISCOVERED_TOOL_BYTES: usize = 1024 * 1024;
const DEFAULT_TASK_POLL_INTERVAL: Duration = Duration::from_secs(1);
const MAX_TASK_POLL_INTERVAL: Duration = Duration::from_secs(30);

pub(super) fn initialize_params(protocol_version: &str) -> Value {
    json!({
        "protocolVersion": protocol_version,
        "capabilities": {
            "roots": {}
        },
        "clientInfo": { "name": CLIENT_NAME, "version": CLIENT_VERSION }
    })
}

/// Builds a JSON-RPC response for a `roots/list` request from the server.
///
/// Returns the given workspace root as the sole entry. The caller must pass
/// the session-level project root — not the process cwd — so that a
/// filesystem server resolves the correct project when the shell's cwd
/// differs from the cosh-core process directory.
pub(super) fn roots_response(id: &Value, workspace_root: &std::path::Path) -> Value {
    debug_assert!(
        workspace_root.is_absolute(),
        "workspace_root passed to roots_response must be absolute"
    );

    // Use Url::from_file_path for correct percent-encoding of special characters,
    // matching copilot-shell's pathToFileURL() behaviour. Callers now absolutize
    // via CliArgs::workspace_root(), so this conversion is expected to succeed.
    let uri = reqwest::Url::from_file_path(workspace_root)
        .expect("absolute workspace_root should produce a valid file:// URI")
        .to_string();
    let name = workspace_root
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("workspace")
        .to_string();
    json!({
        "jsonrpc": "2.0",
        "id": id,
        "result": { "roots": [{ "uri": uri, "name": name }] }
    })
}

pub(super) fn validate_http_endpoint(endpoint: &str) -> Result<reqwest::Url, String> {
    let endpoint = reqwest::Url::parse(endpoint)
        .map_err(|error| format!("invalid MCP HTTP endpoint: {error}"))?;
    if !matches!(endpoint.scheme(), "http" | "https") {
        return Err("MCP HTTP endpoint must use http or https".to_string());
    }
    let loopback = matches!(
        endpoint.host_str(),
        Some("localhost" | "127.0.0.1" | "::1" | "[::1]")
    );
    if endpoint.scheme() == "http" && !loopback {
        return Err("MCP HTTP endpoint must use HTTPS unless it is a loopback URL".to_string());
    }
    Ok(endpoint)
}

/// Runs an explicit MCP management command without starting the agent runtime.
pub(crate) async fn run_command(
    args: McpArgs,
    config: &CoreConfig,
    workspace_root: &std::path::Path,
) -> Result<(), String> {
    match args.command {
        McpCommand::List => print_server_list(config, workspace_root),
        McpCommand::Connect { server } => {
            // Connect re-enables a trusted server; it must not grant startup trust
            // itself, or it would bypass the interactive consent gate (issue #9518).
            let inspection =
                inspect_server(&server, config, "connected", true, workspace_root).await?;
            state::remove_disabled(MCP_SERVERS_STATE, &server)?;
            print_json(&inspection)
        }
        McpCommand::Inspect { server } => {
            let inspection =
                inspect_server(&server, config, "inspected", false, workspace_root).await?;
            print_json(&inspection)
        }
        McpCommand::Refresh { server } => {
            let inspection =
                inspect_server(&server, config, "refreshed", false, workspace_root).await?;
            print_json(&inspection)
        }
        McpCommand::Disconnect { server } => {
            configured_server(config, &server)?;
            state::add_disabled(MCP_SERVERS_STATE, &server)?;
            let credentials_removed = oauth::remove_credentials(&server)?;
            print_json(&McpDisconnectResult {
                server,
                disabled: true,
                credentials_removed,
            })
        }
        McpCommand::Show { server } => {
            let server_config = configured_server(config, &server)?;
            print_json(&show_server(&server, server_config, workspace_root))
        }
        McpCommand::Trust {
            server,
            yes,
            expect_fingerprint,
        } => {
            let server_config = configured_server(config, &server)?;
            require_stdio(&server, server_config)?;
            let current = StdioLaunch::resolve(server_config, workspace_root)?
                .fingerprint(server_config, workspace_root);
            if expect_fingerprint
                .as_ref()
                .is_some_and(|expected| expected != &current)
            {
                return Err(format!(
                    "MCP server '{server}' changed since preview; re-run 'cosh-core mcp show {server}' and trust again"
                ));
            }
            if !yes && !confirm_trust_interactive(&server, server_config)? {
                return Err(format!("trust declined for MCP server '{server}'"));
            }
            let fingerprint = trust::save_pin(&server, current)?;
            print_json(&McpTrustResult {
                server,
                action: "trust",
                trusted: true,
                fingerprint: Some(fingerprint),
                command: Some(server_config.command.clone()),
                args: Some(server_config.args.clone()),
            })
        }
        McpCommand::Untrust { server } => {
            // Revoke by name only: a pin must remain revocable even after the
            // server leaves config or changes transport, so it cannot revive.
            let previous = trust::untrust(&server)?;
            print_json(&McpTrustResult {
                server,
                action: "untrust",
                trusted: false,
                fingerprint: previous,
                command: None,
                args: None,
            })
        }
        McpCommand::Login { server, manual } => {
            let server_config = configured_server(config, &server)?;
            oauth::login(&server, server_config, manual).await
        }
        McpCommand::Logout { server } => oauth::logout(&server),
    }
}

#[derive(Debug, Serialize)]
struct McpServerStatus {
    server: String,
    transport: &'static str,
    enabled: bool,
    has_credentials: bool,
    trusted: bool,
}

#[derive(Debug, Serialize)]
struct McpToolStatus {
    name: String,
    exposed_name: String,
    description: String,
}

#[derive(Debug, Serialize)]
struct McpServerInspection {
    server: String,
    action: &'static str,
    transport: &'static str,
    tools: Vec<McpToolStatus>,
}

#[derive(Debug, Serialize)]
struct McpDisconnectResult {
    server: String,
    disabled: bool,
    credentials_removed: bool,
}

#[derive(Debug, Serialize)]
struct McpServerShowResult {
    server: String,
    action: &'static str,
    transport: &'static str,
    command: String,
    args: Vec<String>,
    env_keys: Vec<String>,
    fingerprint: Option<String>,
    trusted: bool,
}

#[derive(Debug, Serialize)]
struct McpTrustResult {
    server: String,
    action: &'static str,
    trusted: bool,
    fingerprint: Option<String>,
    command: Option<String>,
    args: Option<Vec<String>>,
}

fn configured_server<'a>(
    config: &'a CoreConfig,
    server: &str,
) -> Result<&'a McpServerConfig, String> {
    config
        .mcp
        .servers
        .get(server)
        .ok_or_else(|| format!("MCP server '{server}' is not configured"))
}

fn transport(config: &McpServerConfig) -> &'static str {
    if config.url.is_some() {
        "streamable_http"
    } else {
        "stdio"
    }
}

fn is_stdio_server(config: &McpServerConfig) -> bool {
    config.url.is_none() && !config.command.trim().is_empty()
}

fn require_stdio(server: &str, config: &McpServerConfig) -> Result<(), String> {
    if is_stdio_server(config) {
        Ok(())
    } else {
        Err(format!(
            "MCP server '{server}' is not command-based; startup trust applies to stdio servers"
        ))
    }
}

fn require_trusted_stdio(
    trusted: &BTreeMap<String, String>,
    server: &str,
    config: &McpServerConfig,
    workspace_root: &Path,
) -> Result<Option<StdioLaunch>, String> {
    if !is_stdio_server(config) {
        return Ok(None);
    }
    let untrusted = || {
        format!(
            "MCP server '{server}' is not trusted for startup; run 'cosh-core mcp trust {server}'"
        )
    };
    let pin = trusted.get(server).ok_or_else(untrusted)?;
    let launch = StdioLaunch::resolve(config, workspace_root)?;
    if &launch.fingerprint(config, workspace_root) != pin {
        return Err(untrusted());
    }
    Ok(Some(launch))
}

/// Shows the resolved command and asks for an explicit terminal confirmation.
/// Non-interactive callers fail closed unless they pass `--yes`, so an agent
/// cannot silently self-authorize startup through a piped stdin.
fn confirm_trust_interactive(server: &str, config: &McpServerConfig) -> Result<bool, String> {
    use std::io::IsTerminal;
    if !std::io::stdin().is_terminal() {
        return Err(format!(
            "trusting '{server}' needs interactive confirmation; run in a terminal or pass --yes"
        ));
    }
    // Preview the literal config (keeping ${VAR} references) so a refused or
    // piped call never echoes env-resolved credentials to stderr.
    eprintln!("MCP server '{server}' would start at session startup:");
    eprintln!("  command: {}", config.command);
    eprintln!("  args: {}", config.args.join(" "));
    eprint!("Trust this server to start automatically? [y/N] ");
    let mut answer = String::new();
    std::io::stdin()
        .read_line(&mut answer)
        .map_err(|error| format!("failed to read confirmation: {error}"))?;
    Ok(matches!(
        answer.trim().to_ascii_lowercase().as_str(),
        "y" | "yes"
    ))
}

fn show_server(
    server: &str,
    config: &McpServerConfig,
    workspace_root: &std::path::Path,
) -> McpServerShowResult {
    let mut env_keys: Vec<String> = config.env.keys().cloned().collect();
    env_keys.sort();
    let fingerprint = if is_stdio_server(config) {
        StdioLaunch::resolve(config, workspace_root)
            .ok()
            .map(|launch| launch.fingerprint(config, workspace_root))
    } else {
        Some(trust::http_fingerprint(config, workspace_root))
    };
    let trusted = !is_stdio_server(config)
        || fingerprint
            .as_ref()
            .is_some_and(|pin| trust::load_trusted().get(server) == Some(pin));
    McpServerShowResult {
        server: server.to_string(),
        action: "show",
        transport: transport(config),
        // Show the literal config bytes, not env-expanded values: an arg such as
        // "${API_TOKEN}" must not leak the resolved secret into JSON the agent
        // can read. The fingerprint still binds the expanded identity.
        command: config.command.clone(),
        args: config.args.clone(),
        env_keys,
        fingerprint,
        trusted,
    }
}

fn print_json(value: &impl Serialize) -> Result<(), String> {
    let output = serde_json::to_string_pretty(value)
        .map_err(|error| format!("failed to serialize MCP status: {error}"))?;
    println!("{output}");
    Ok(())
}

fn print_server_list(config: &CoreConfig, workspace_root: &std::path::Path) -> Result<(), String> {
    let disabled = state::load_disabled_checked(MCP_SERVERS_STATE)?;
    let trusted = trust::load_trusted();
    let mut servers = Vec::new();
    for (server, server_config) in &config.mcp.servers {
        servers.push(McpServerStatus {
            server: server.clone(),
            transport: transport(server_config),
            enabled: !disabled.contains(server),
            has_credentials: server_config.bearer_token.is_some()
                || oauth::has_credentials(server)?,
            trusted: require_trusted_stdio(&trusted, server, server_config, workspace_root).is_ok(),
        });
    }
    servers.sort_by(|left, right| left.server.cmp(&right.server));
    print_json(&servers)
}

async fn inspect_server(
    server: &str,
    config: &CoreConfig,
    action: &'static str,
    allow_disconnected: bool,
    workspace_root: &std::path::Path,
) -> Result<McpServerInspection, String> {
    let server_config = configured_server(config, server)?;
    let launch = if is_stdio_server(server_config) {
        require_trusted_stdio(
            &trust::load_trusted(),
            server,
            server_config,
            workspace_root,
        )?
    } else {
        None
    };
    if !allow_disconnected && state::load_disabled_checked(MCP_SERVERS_STATE)?.contains(server) {
        return Err(format!(
            "MCP server '{server}' is disconnected; run 'cosh-core mcp connect {server}'"
        ));
    }
    let client =
        McpClient::new(server, server_config, workspace_root, launch.as_ref(), None).await?;
    let tools = client.discover(server_config, workspace_root).await?;
    let tools = tools
        .into_iter()
        .filter(|tool| tool_is_allowed(&tool.name, server_config.allowed_tools.as_deref()))
        .map(|tool| McpToolStatus {
            exposed_name: exposed_tool_name(server, &tool.name),
            name: tool.name,
            description: tool.description,
        })
        .collect();
    client.close().await?;
    Ok(McpServerInspection {
        server: server.to_string(),
        action,
        transport: transport(server_config),
        tools,
    })
}

/// Connects to every configured trusted server and registers its discovered tools.
///
/// A failed server is logged and skipped so one optional integration does not stop
/// the agent from starting.
pub async fn register_configured_tools(
    registry: &mut ToolRegistry,
    servers: &HashMap<String, StartupMcpServer>,
    workspace_root: &std::path::Path,
) {
    let disabled = match state::load_disabled_checked(MCP_SERVERS_STATE) {
        Ok(disabled) => disabled,
        Err(error) => {
            tracing::warn!(
                ?error,
                "cannot load MCP disconnect state; skipping all configured MCP servers"
            );
            return;
        }
    };
    let mut names: Vec<_> = servers.keys().collect();
    names.sort();

    for server_name in names {
        if disabled.contains(server_name) {
            tracing::info!(server = server_name, "MCP server is disconnected");
            continue;
        }
        let Some(StartupMcpServer { config, launch }) = servers.get(server_name) else {
            continue;
        };
        let result = async {
            let client = Arc::new(
                McpClient::new(server_name, config, workspace_root, launch.as_ref(), None).await?,
            );
            let tools = client.discover(config, workspace_root).await?;
            Ok::<_, String>((client, tools))
        }
        .await;
        match result {
            Ok((client, tools)) => {
                let _ = register_server_tools(registry, server_name, config, client, tools, false);
            }
            Err(error) => {
                tracing::warn!(server = server_name, %error, "failed to start MCP server");
            }
        }
    }
}

#[derive(Default)]
pub(crate) struct SelectedMcpSessions {
    clients: Vec<Arc<McpClient>>,
}

impl SelectedMcpSessions {
    pub(crate) async fn close(self) {
        futures::future::join_all(self.clients.into_iter().map(|client| async move {
            if client.close().await.is_err() {
                tracing::warn!(
                    server = client.server_name,
                    "failed to close selected MCP session"
                );
            }
        }))
        .await;
    }
}

pub(crate) async fn register_selected_tools(
    registry: &mut ToolRegistry,
    servers: &HashMap<String, McpServerConfig>,
    names: &[String],
    workspace_root: &Path,
    allow_stdio: bool,
    cleanup_failure: &Arc<AtomicBool>,
    sessions: &mut SelectedMcpSessions,
) -> Result<(), (&'static str, String)> {
    let mut names = names.to_vec();
    names.sort();
    names.dedup();
    let mut selected = Vec::with_capacity(names.len());
    for name in names {
        let config = servers.get(&name).ok_or_else(|| {
            (
                "mcp_unavailable",
                format!("MCP server {name:?} is not configured"),
            )
        })?;
        if is_stdio_server(config) && !allow_stdio {
            return Err((
                "execution_forbidden",
                format!("deployment policy forbids starting MCP server {name:?}"),
            ));
        }
        selected.push((name, config.clone()));
    }

    let workspace = workspace_root.to_path_buf();
    let selected = tokio::task::spawn_blocking(move || {
        let disabled = state::load_disabled_checked(MCP_SERVERS_STATE)?;
        let trusted = if selected.iter().any(|(_, config)| is_stdio_server(config)) {
            trust::load_trusted_checked()?
        } else {
            BTreeMap::new()
        };
        selected
            .into_iter()
            .map(|(name, config)| {
                if disabled.contains(&name) {
                    return Err(format!("MCP server {name:?} is disconnected"));
                }
                let launch =
                    require_trusted_stdio(&trusted, &name, &config, &workspace).map_err(|error| {
                        tracing::warn!(server = ?name, ?error, "selected MCP stdio launch could not be validated");
                        format!(
                            "MCP server {name:?} requires stdio trust for its configured command"
                        )
                    })?;
                Ok((name, StartupMcpServer { config, launch }))
            })
            .collect::<Result<Vec<_>, String>>()
    })
    .await
    .map_err(|_| {
        (
            "mcp_unavailable",
            "cannot validate selected MCP servers".to_string(),
        )
    })?
    .map_err(|error| ("mcp_unavailable", error))?;

    for (name, StartupMcpServer { config, launch }) in selected {
        let unavailable = |error: McpStartupError| {
            // Transport errors can contain endpoint credentials or server response text.
            tracing::warn!(server = ?name, reason = error.reason, "selected MCP server is unavailable");
            ("mcp_unavailable", format!("cannot connect to or discover tools from MCP server {name:?}; check its configuration and credentials"))
        };
        let client = Arc::new(
            McpClient::new(
                &name,
                &config,
                workspace_root,
                launch.as_ref(),
                Some(cleanup_failure),
            )
            .await
            .map_err(unavailable)?,
        );
        if config.url.is_some() {
            sessions.clients.push(Arc::clone(&client));
        }
        let tools = client
            .discover(&config, workspace_root)
            .await
            .map_err(unavailable)?;
        if register_server_tools(registry, &name, &config, client, tools, true)
            .map_err(|error| ("mcp_unavailable", error))?
            == 0
        {
            return Err((
                "mcp_unavailable",
                format!("MCP server {name:?} exposes no usable tools"),
            ));
        }
    }
    Ok(())
}

fn register_server_tools(
    registry: &mut ToolRegistry,
    server_name: &str,
    config: &McpServerConfig,
    client: Arc<McpClient>,
    tools: Vec<DiscoveredTool>,
    strict: bool,
) -> Result<usize, String> {
    let mut registered = 0;
    for tool in tools {
        if !tool_is_allowed(&tool.name, config.allowed_tools.as_deref()) {
            tracing::info!(
                server = server_name,
                tool = tool.name,
                "MCP tool excluded by allowlist"
            );
            continue;
        }
        let exposed_name = exposed_tool_name(server_name, &tool.name);
        if registry.contains(&exposed_name) {
            if strict {
                return Err(format!(
                    "MCP server {server_name:?} exposes a conflicting tool name {exposed_name:?}"
                ));
            }
            tracing::warn!(
                server = server_name,
                tool = tool.name,
                exposed_name,
                "skipping MCP tool because its exposed name collides"
            );
            continue;
        }
        registry.register(Box::new(McpTool {
            exposed_name,
            remote_name: tool.name,
            description: tool.description,
            input_schema: tool.input_schema,
            task_required: tool.task_required,
            client: Arc::clone(&client),
        }));
        registered += 1;
    }
    Ok(registered)
}

pub struct StartupMcpServer {
    config: McpServerConfig,
    launch: Option<StdioLaunch>,
}

/// Partitions configured servers into the set allowed to auto-start and the names
/// of stdio servers still awaiting an explicit trust decision (issue #9518).
///
/// Startup is code execution driven by a writable config, so a stdio server runs
/// automatically only once its command/args/env fingerprint is pinned. HTTP servers
/// contact a remote endpoint without local execution. Management commands check
/// stdio trust before starting a server as well.
pub fn partition_startup_servers(
    servers: &HashMap<String, McpServerConfig>,
    workspace_root: &std::path::Path,
) -> (HashMap<String, StartupMcpServer>, Vec<String>) {
    let trusted = trust::load_trusted();
    let disabled = state::load_disabled(MCP_SERVERS_STATE);
    let mut allowed = HashMap::new();
    let mut untrusted = Vec::new();
    for (name, config) in servers {
        let Ok(launch) = require_trusted_stdio(&trusted, name, config, workspace_root) else {
            // Untrusted stdio never enters the connect set, even when disconnected:
            // a later disabled-state change must not slip it past the trust gate.
            // A disconnected server is already opted out; do not nag about trust.
            if !disabled.contains(name) {
                tracing::info!(
                    server = name.as_str(),
                    "MCP stdio server untrusted; skipping startup spawn until 'cosh-core mcp trust'"
                );
                untrusted.push(name.clone());
            }
            continue;
        };
        allowed.insert(
            name.clone(),
            StartupMcpServer {
                config: config.clone(),
                launch,
            },
        );
    }
    untrusted.sort();
    (allowed, untrusted)
}

fn tool_is_allowed(tool_name: &str, allowed_tools: Option<&[String]>) -> bool {
    allowed_tools
        .map(|tools| tools.iter().any(|allowed| allowed == tool_name))
        .unwrap_or(true)
}

fn exposed_tool_name(server_name: &str, tool_name: &str) -> String {
    let mut name = format!(
        "mcp__{}__{}",
        sanitize_identifier(server_name),
        sanitize_identifier(tool_name)
    );
    if name.len() > MAX_TOOL_NAME_LEN {
        name.truncate(MAX_TOOL_NAME_LEN);
    }
    name
}

pub(super) fn sanitize_identifier(value: &str) -> String {
    value
        .chars()
        .map(|c| match c {
            'a'..='z' | 'A'..='Z' | '0'..='9' | '_' | '-' => c,
            _ => '_',
        })
        .collect()
}

#[derive(Debug)]
struct DiscoveredTool {
    name: String,
    description: String,
    input_schema: Value,
    task_required: bool,
}

struct McpTool {
    exposed_name: String,
    remote_name: String,
    description: String,
    input_schema: Value,
    task_required: bool,
    client: Arc<McpClient>,
}

#[async_trait]
impl Tool for McpTool {
    fn name(&self) -> &str {
        &self.exposed_name
    }

    fn description(&self) -> &str {
        &self.description
    }

    fn parameters_schema(&self) -> Value {
        self.input_schema.clone()
    }

    fn kind(&self) -> ToolKind {
        ToolKind::Mcp
    }

    fn mcp_server_name(&self) -> Option<&str> {
        Some(&self.client.server_name)
    }

    async fn invoke(&self, params: Value, ctx: &ToolContext) -> Result<ToolResult, String> {
        let result = if self.task_required {
            self.client.call_task_tool(&self.remote_name, params).await
        } else {
            self.client.call_tool(&self.remote_name, params).await
        }?;
        Ok(format_tool_result(&result, ctx.retain_mcp_result()))
    }
}

struct McpStartupError {
    reason: &'static str,
    detail: String,
}

impl McpStartupError {
    fn new(reason: &'static str, detail: impl Into<String>) -> Self {
        Self {
            reason,
            detail: detail.into(),
        }
    }
}

impl From<McpStartupError> for String {
    fn from(error: McpStartupError) -> Self {
        error.detail
    }
}

struct McpClient {
    server_name: String,
    timeout: Duration,
    startup_timeout: Duration,
    protocol_version: Mutex<String>,
    supports_tool_tasks: Mutex<bool>,
    connection: Mutex<McpConnection>,
}

impl McpClient {
    #[cfg(test)]
    async fn connect(
        server_name: &str,
        config: &McpServerConfig,
        workspace_root: &std::path::Path,
    ) -> Result<(Self, Vec<DiscoveredTool>), String> {
        let launch = is_stdio_server(config)
            .then(|| StdioLaunch::resolve(config, workspace_root))
            .transpose()?;
        let client = Self::new(server_name, config, workspace_root, launch.as_ref(), None).await?;
        let tools = client.discover(config, workspace_root).await?;
        Ok((client, tools))
    }

    async fn new(
        server_name: &str,
        config: &McpServerConfig,
        workspace_root: &Path,
        launch: Option<&StdioLaunch>,
        cleanup_failure: Option<&Arc<AtomicBool>>,
    ) -> Result<Self, McpStartupError> {
        if config.timeout_ms == 0 {
            return Err(McpStartupError::new(
                "invalid_timeout",
                "MCP timeout_ms must be greater than zero",
            ));
        }
        if config.startup_timeout_ms == 0 {
            return Err(McpStartupError::new(
                "invalid_startup_timeout",
                "MCP startup_timeout_ms must be greater than zero",
            ));
        }

        let (connection, protocol_version) = match (&config.url, config.command.trim().is_empty()) {
            (Some(_), false) => {
                return Err(McpStartupError::new(
                    "conflicting_transport_config",
                    "MCP server config must specify either url or command, not both",
                ))
            }
            (Some(url), true) => (
                McpConnection::Http(
                    http::HttpConnection::new(
                        server_name,
                        url,
                        config.bearer_token.as_deref(),
                        config.oauth.resource.as_deref(),
                        workspace_root.to_path_buf(),
                    )
                    .await
                    .map_err(|error| McpStartupError::new("http_configuration", error))?,
                ),
                MCP_PROTOCOL_VERSION,
            ),
            (None, true) => {
                return Err(McpStartupError::new(
                    "missing_transport_config",
                    "MCP command or url must be configured",
                ))
            }
            (None, false) => (
                McpConnection::Stdio(
                    StdioConnection::spawn(
                        launch.ok_or_else(|| {
                            McpStartupError::new(
                                "unresolved_stdio_command",
                                "MCP stdio command has not been resolved",
                            )
                        })?,
                        workspace_root.to_path_buf(),
                        cleanup_failure,
                    )
                    .map_err(|error| McpStartupError::new("stdio_spawn", error))?,
                ),
                MCP_PROTOCOL_VERSION,
            ),
        };
        Ok(Self {
            server_name: server_name.to_string(),
            timeout: Duration::from_millis(config.timeout_ms),
            startup_timeout: Duration::from_millis(config.startup_timeout_ms),
            protocol_version: Mutex::new(protocol_version.to_string()),
            supports_tool_tasks: Mutex::new(false),
            connection: Mutex::new(connection),
        })
    }

    async fn discover(
        &self,
        config: &McpServerConfig,
        workspace_root: &Path,
    ) -> Result<Vec<DiscoveredTool>, McpStartupError> {
        if let Err(error) = self.initialize().await {
            if error != http::LEGACY_FALLBACK_ERROR {
                return Err(McpStartupError::new("initialize", error));
            }
            let url = config.url.as_deref().ok_or_else(|| {
                McpStartupError::new(
                    "missing_legacy_endpoint",
                    "MCP legacy fallback requires an HTTP endpoint",
                )
            })?;
            let legacy = http::LegacyHttpConnection::connect(
                &self.server_name,
                url,
                config.bearer_token.as_deref(),
                config.oauth.resource.as_deref(),
                workspace_root.to_path_buf(),
            )
            .await
            .map_err(|error| McpStartupError::new("legacy_http_connect", error))?;
            *self.connection.lock().await = McpConnection::LegacyHttp(legacy);
            *self.protocol_version.lock().await = "2024-11-05".to_string();
            self.initialize()
                .await
                .map_err(|error| McpStartupError::new("legacy_initialize", error))?;
        }
        timeout(self.startup_timeout, self.list_tools())
            .await
            .map_err(|_| {
                McpStartupError::new(
                    "list_tools_timeout",
                    format!(
                        "MCP tool discovery timed out for server {}",
                        self.server_name
                    ),
                )
            })?
            .map_err(|error| McpStartupError::new("list_tools", error))
    }

    async fn initialize(&self) -> Result<(), String> {
        let requested_protocol_version = self.protocol_version().await;
        let result = self
            .request_once_with_timeout(
                self.startup_timeout,
                "initialize",
                initialize_params(&requested_protocol_version),
            )
            .await?;
        let protocol_version = result
            .get("protocolVersion")
            .and_then(Value::as_str)
            .ok_or_else(|| "MCP initialize response has no protocolVersion".to_string())?;
        if !supports_protocol_version(&requested_protocol_version, protocol_version) {
            return Err(format!(
                "MCP server {} negotiated unsupported protocol version {protocol_version}",
                self.server_name
            ));
        }
        *self.protocol_version.lock().await = protocol_version.to_string();
        if result.pointer("/capabilities/tools").is_none() {
            return Err(format!(
                "MCP server {} does not advertise tools capability",
                self.server_name
            ));
        }
        *self.supports_tool_tasks.lock().await =
            server_supports_tool_tasks(protocol_version, &result);
        self.notify_once("notifications/initialized", json!({}))
            .await
    }

    async fn list_tools(&self) -> Result<Vec<DiscoveredTool>, String> {
        let mut cursor: Option<String> = None;
        let mut seen_cursors = HashSet::new();
        let mut tools = Vec::new();
        let mut tool_bytes = 0;

        for _ in 0..MAX_TOOL_LIST_PAGES {
            let mut params = serde_json::Map::new();
            if let Some(ref cursor) = cursor {
                params.insert("cursor".to_string(), Value::String(cursor.clone()));
            }
            let result = self
                .request_with_timeout(self.startup_timeout, "tools/list", Value::Object(params))
                .await?;
            let page = result
                .get("tools")
                .and_then(Value::as_array)
                .ok_or_else(|| "MCP tools/list response has no tools array".to_string())?;

            for raw_tool in page {
                let serialized = serde_json::to_vec(raw_tool)
                    .map_err(|error| format!("failed to measure MCP tools/list item: {error}"))?;
                tool_bytes += serialized.len();
                if tool_bytes > MAX_DISCOVERED_TOOL_BYTES {
                    return Err(format!(
                        "MCP tools/list exceeded maximum total size of {MAX_DISCOVERED_TOOL_BYTES} bytes"
                    ));
                }
                if tools.len() == MAX_DISCOVERED_TOOLS {
                    return Err(format!(
                        "MCP tools/list exceeded maximum tool count of {MAX_DISCOVERED_TOOLS}"
                    ));
                }
                let name = raw_tool
                    .get("name")
                    .and_then(Value::as_str)
                    .filter(|name| !name.is_empty())
                    .ok_or_else(|| "MCP tools/list item has no name".to_string())?;
                let description = raw_tool
                    .get("description")
                    .and_then(Value::as_str)
                    .unwrap_or("No description provided by MCP server.");
                let input_schema = raw_tool
                    .get("inputSchema")
                    .cloned()
                    .unwrap_or_else(|| json!({ "type": "object", "properties": {} }));
                let task_required = tool_requires_task(raw_tool);
                tools.push(DiscoveredTool {
                    name: name.to_string(),
                    description: format!("{description} (from {} MCP server)", self.server_name),
                    input_schema,
                    task_required,
                });
            }

            let next_cursor = result
                .get("nextCursor")
                .and_then(Value::as_str)
                .filter(|cursor| !cursor.is_empty())
                .map(ToString::to_string);
            match next_cursor {
                Some(next_cursor) if seen_cursors.insert(next_cursor.clone()) => {
                    cursor = Some(next_cursor);
                }
                Some(next_cursor) => {
                    return Err(format!(
                        "MCP tools/list returned repeated cursor: {next_cursor}"
                    ));
                }
                None => return Ok(tools),
            }
        }

        Err(format!(
            "MCP tools/list exceeded maximum page count of {MAX_TOOL_LIST_PAGES}"
        ))
    }

    async fn call_tool(&self, tool_name: &str, arguments: Value) -> Result<Value, String> {
        self.request(
            "tools/call",
            json!({ "name": tool_name, "arguments": arguments }),
        )
        .await
    }

    async fn call_task_tool(&self, tool_name: &str, arguments: Value) -> Result<Value, String> {
        if !*self.supports_tool_tasks.lock().await {
            return Err(format!(
                "MCP tool '{tool_name}' requires task execution, but server {} does not support \
                 task-augmented tools/call in the negotiated MCP session",
                self.server_name
            ));
        }

        let result = self
            .request(
                "tools/call",
                json!({ "name": tool_name, "arguments": arguments, "task": {} }),
            )
            .await?;
        let task_id = result
            .pointer("/task/taskId")
            .and_then(Value::as_str)
            .filter(|task_id| !task_id.is_empty())
            .ok_or_else(|| {
                format!(
                    "MCP task response for tool '{tool_name}' from server {} has no task.taskId",
                    self.server_name
                )
            })?
            .to_string();
        self.wait_for_task(&task_id, &result["task"], tool_name)
            .await?;
        self.request("tasks/result", json!({ "taskId": task_id }))
            .await
    }

    async fn wait_for_task(
        &self,
        task_id: &str,
        initial_task: &Value,
        tool_name: &str,
    ) -> Result<(), String> {
        let ttl = match initial_task.get("ttl") {
            Some(Value::Null) => None,
            Some(ttl) => Some(Duration::from_millis(ttl.as_u64().ok_or_else(|| {
                format!(
                    "MCP task '{task_id}' for tool '{tool_name}' from server {} has invalid ttl",
                    self.server_name
                )
            })?)),
            None => {
                return Err(format!(
                    "MCP task '{task_id}' for tool '{tool_name}' from server {} has no ttl",
                    self.server_name
                ));
            }
        };
        // Measure from receipt to avoid relying on clock synchronization with the server.
        let deadline = match ttl {
            Some(ttl) => Some(Instant::now().checked_add(ttl).ok_or_else(|| {
                format!(
                    "MCP task '{task_id}' for tool '{tool_name}' from server {} has ttl too large",
                    self.server_name
                )
            })?),
            None => None,
        };
        let ttl_expired = || {
            format!(
                "MCP task '{task_id}' for tool '{tool_name}' on server {} exceeded its ttl",
                self.server_name
            )
        };
        let mut task = initial_task.clone();
        loop {
            let status = task.get("status").and_then(Value::as_str).ok_or_else(|| {
                format!(
                    "MCP task '{task_id}' for tool '{tool_name}' from server {} has no status",
                    self.server_name
                )
            })?;
            match status {
                "completed" => return Ok(()),
                "working" => {}
                "failed" | "cancelled" | "input_required" => {
                    let message = task
                        .get("statusMessage")
                        .and_then(Value::as_str)
                        .filter(|message| !message.is_empty())
                        .map(|message| format!(": {message}"))
                        .unwrap_or_default();
                    return Err(format!(
                        "MCP task '{task_id}' for tool '{tool_name}' on server {} reached status \
                         '{status}'{message}",
                        self.server_name
                    ));
                }
                other => {
                    return Err(format!(
                        "MCP task '{task_id}' for tool '{tool_name}' from server {} has unknown \
                         status '{other}'",
                        self.server_name
                    ));
                }
            }

            let poll_interval = match deadline {
                Some(deadline) => {
                    let remaining = deadline.saturating_duration_since(Instant::now());
                    if remaining.is_zero() {
                        return Err(ttl_expired());
                    }
                    task_poll_interval(&task).min(remaining)
                }
                None => task_poll_interval(&task),
            };
            sleep(poll_interval).await;
            let request = self.request("tasks/get", json!({ "taskId": task_id }));
            task = match deadline {
                Some(deadline) => timeout_at(deadline, request)
                    .await
                    .map_err(|_| ttl_expired())??,
                None => request.await?,
            };
        }
    }

    async fn request(&self, method: &str, params: Value) -> Result<Value, String> {
        self.request_with_timeout(self.timeout, method, params)
            .await
    }

    async fn request_with_timeout(
        &self,
        request_timeout: Duration,
        method: &str,
        params: Value,
    ) -> Result<Value, String> {
        let result = self
            .request_once_with_timeout(request_timeout, method, params.clone())
            .await;
        if matches!(&result, Err(error) if error == http::SESSION_EXPIRED_ERROR) {
            self.initialize().await?;
            return self
                .request_once_with_timeout(request_timeout, method, params)
                .await;
        }
        if matches!(&result, Err(error) if error == http::SESSION_EXPIRED_DURING_STREAM_ERROR) {
            // Re-establish a fresh session for subsequent calls, but do not
            // silently replay an RPC the server already accepted before the
            // SSE stream expired.
            let _ = self.initialize().await;
        }
        result
    }

    async fn request_once_with_timeout(
        &self,
        request_timeout: Duration,
        method: &str,
        params: Value,
    ) -> Result<Value, String> {
        let protocol_version = self.protocol_version().await;
        let mut connection = self.connection.lock().await;
        timeout(
            request_timeout,
            connection.request(&protocol_version, method, params),
        )
        .await
        .map_err(|_| {
            format!(
                "MCP request '{method}' timed out for server {}",
                self.server_name
            )
        })?
    }

    async fn notify_once(&self, method: &str, params: Value) -> Result<(), String> {
        let protocol_version = self.protocol_version().await;
        let mut connection = self.connection.lock().await;
        timeout(
            self.timeout,
            connection.notify(&protocol_version, method, params),
        )
        .await
        .map_err(|_| {
            format!(
                "MCP notification '{method}' timed out for server {}",
                self.server_name
            )
        })?
    }

    async fn protocol_version(&self) -> String {
        self.protocol_version.lock().await.clone()
    }

    async fn close(&self) -> Result<(), String> {
        let protocol_version = self.protocol_version().await;
        let mut connection = self.connection.lock().await;
        timeout(self.timeout, connection.close(&protocol_version))
            .await
            .map_err(|_| {
                format!(
                    "MCP session close timed out for server {}",
                    self.server_name
                )
            })?
    }
}

fn tool_requires_task(tool: &Value) -> bool {
    tool.pointer("/execution/taskSupport")
        .and_then(Value::as_str)
        == Some("required")
}

fn server_supports_tool_tasks(protocol_version: &str, initialize_result: &Value) -> bool {
    protocol_version == MCP_PROTOCOL_VERSION
        && initialize_result
            .pointer("/capabilities/tasks/requests/tools/call")
            .is_some_and(Value::is_object)
}

fn task_poll_interval(task: &Value) -> Duration {
    task.get("pollInterval")
        .and_then(Value::as_u64)
        .filter(|interval| *interval > 0)
        .map(Duration::from_millis)
        .unwrap_or(DEFAULT_TASK_POLL_INTERVAL)
        .min(MAX_TASK_POLL_INTERVAL)
}

fn supports_protocol_version(requested: &str, negotiated: &str) -> bool {
    negotiated == requested
        || (requested == MCP_PROTOCOL_VERSION
            && MCP_COMPATIBLE_PROTOCOL_VERSIONS.contains(&negotiated))
}

enum McpConnection {
    Stdio(StdioConnection),
    Http(http::HttpConnection),
    LegacyHttp(http::LegacyHttpConnection),
}

impl McpConnection {
    async fn request(
        &mut self,
        protocol_version: &str,
        method: &str,
        params: Value,
    ) -> Result<Value, String> {
        match self {
            Self::Stdio(connection) => connection.request(method, params).await,
            Self::Http(connection) => connection.request(protocol_version, method, params).await,
            Self::LegacyHttp(connection) => connection.request(method, params).await,
        }
    }

    async fn notify(
        &mut self,
        protocol_version: &str,
        method: &str,
        params: Value,
    ) -> Result<(), String> {
        match self {
            Self::Stdio(connection) => connection.notify(method, params).await,
            Self::Http(connection) => connection.notify(protocol_version, method, params).await,
            Self::LegacyHttp(connection) => connection.notify(method, params).await,
        }
    }

    async fn close(&mut self, protocol_version: &str) -> Result<(), String> {
        match self {
            Self::Stdio(_) => Ok(()),
            Self::Http(connection) => connection.close(protocol_version).await,
            Self::LegacyHttp(_) => Ok(()),
        }
    }
}

struct StdioConnection {
    _process_group: Option<ProcessGroupGuard>,
    // Keep the process handle alive for the lifetime of its stdio connection.
    #[allow(dead_code)]
    child: tokio::process::Child,
    stdin: ChildStdin,
    stdout: BufReader<ChildStdout>,
    // Consumed bytes must outlive a cancelled request waiting for the rest of a frame.
    pending_line: Vec<u8>,
    discarding_oversized_line: bool,
    next_request_id: u64,
    workspace_root: std::path::PathBuf,
}

impl StdioConnection {
    fn spawn(
        launch: &StdioLaunch,
        workspace_root: std::path::PathBuf,
        cleanup_failure: Option<&Arc<AtomicBool>>,
    ) -> Result<Self, String> {
        let mut command = Command::new(launch.target.as_ref().unwrap_or(&launch.executable));
        #[cfg(unix)]
        if launch.target.is_some() {
            command.arg0(&launch.executable);
        }
        command
            .args(&launch.args)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::inherit())
            .kill_on_drop(true);
        // Anchor the child cwd to the workspace root so relative script arguments
        // resolve against the same directory the trust pin binds. The pin binds the
        // workspace-root path; when the directory is absent the spawn falls back to
        // the inherited cwd (a vanished-workspace residual noted for follow-up).
        if cleanup_failure.is_some() || workspace_root.is_dir() {
            command.current_dir(&workspace_root);
        }
        configure_child_environment(&mut command, launch)?;
        if cleanup_failure.is_some() {
            cosh_platform::process::isolate_process_session(command.as_std_mut());
        }

        let mut child = command.spawn().map_err(|error| {
            format!(
                "failed to start MCP command '{}': {error}",
                launch.executable.display()
            )
        })?;
        let process_group =
            cleanup_failure.map(|status| ProcessGroupGuard::supervise(&child, Arc::clone(status)));
        let stdin = child
            .stdin
            .take()
            .ok_or_else(|| "failed to capture MCP process stdin".to_string())?;
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| "failed to capture MCP process stdout".to_string())?;
        Ok(Self {
            _process_group: process_group,
            child,
            stdin,
            stdout: BufReader::new(stdout),
            pending_line: Vec::new(),
            discarding_oversized_line: false,
            next_request_id: 1,
            workspace_root,
        })
    }

    async fn request(&mut self, method: &str, params: Value) -> Result<Value, String> {
        let id = self.next_request_id;
        self.next_request_id += 1;
        self.write_message(json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": method,
            "params": params,
        }))
        .await?;

        loop {
            let line = self
                .read_message()
                .await?
                .ok_or_else(|| "MCP server closed stdout before responding".to_string())?;
            let message: Value = serde_json::from_slice(&line)
                .map_err(|error| format!("MCP server emitted invalid JSON-RPC: {error}"))?;

            let messages = match message {
                Value::Array(messages) => messages,
                message => vec![message],
            };
            for message in messages {
                if message.get("method").is_some() && message.get("id").is_some() {
                    self.respond_to_server_request(message).await?;
                    continue;
                }
                if message.get("id").and_then(Value::as_u64) != Some(id) {
                    continue;
                }
                if let Some(error) = message.get("error") {
                    let description = error
                        .get("message")
                        .and_then(Value::as_str)
                        .unwrap_or("unknown MCP server error");
                    return Err(format!("MCP request '{method}' failed: {description}"));
                }
                return message
                    .get("result")
                    .cloned()
                    .ok_or_else(|| format!("MCP response to '{method}' has no result"));
            }
        }
    }

    /// Reads one newline-delimited MCP message without allowing a server to grow memory without
    /// bound before JSON parsing begins.
    async fn read_message(&mut self) -> Result<Option<Vec<u8>>, String> {
        loop {
            let (consumed, has_newline) = {
                let buffer = self
                    .stdout
                    .fill_buf()
                    .await
                    .map_err(|error| format!("failed to read MCP response: {error}"))?;
                if buffer.is_empty() {
                    return if self.pending_line.is_empty() {
                        Ok(None)
                    } else {
                        Ok(Some(std::mem::take(&mut self.pending_line)))
                    };
                }

                let take = buffer
                    .iter()
                    .position(|byte| *byte == b'\n')
                    .map_or(buffer.len(), |position| position + 1);
                if self.pending_line.len() + take > MAX_MCP_MESSAGE_BYTES {
                    self.pending_line.clear();
                    self.discarding_oversized_line = buffer[take - 1] != b'\n';
                    self.stdout.consume(take);
                    return Err(format!(
                        "MCP message exceeds maximum size of {MAX_MCP_MESSAGE_BYTES} bytes"
                    ));
                }
                self.pending_line.extend_from_slice(&buffer[..take]);
                (take, self.pending_line.last() == Some(&b'\n'))
            };
            self.stdout.consume(consumed);
            if has_newline {
                self.pending_line.pop();
                return Ok(Some(std::mem::take(&mut self.pending_line)));
            }
        }
    }

    async fn notify(&mut self, method: &str, params: Value) -> Result<(), String> {
        self.write_message(json!({
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        }))
        .await
    }

    async fn respond_to_server_request(&mut self, message: Value) -> Result<(), String> {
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
        self.write_message(response).await
    }

    // Discard only the rejected frame before sending another operation. The
    // request deadline may cancel this drain, so retain its state across calls.
    async fn discard_oversized_line(&mut self) -> Result<(), String> {
        while self.discarding_oversized_line {
            let buffer = self
                .stdout
                .fill_buf()
                .await
                .map_err(|error| format!("failed to read MCP response: {error}"))?;
            if buffer.is_empty() {
                return Err("MCP server closed stdout during oversized response".to_string());
            }
            let newline = buffer.iter().position(|byte| *byte == b'\n');
            let take = newline.map_or(buffer.len(), |position| position + 1);
            self.stdout.consume(take);
            self.discarding_oversized_line = newline.is_none();
        }
        Ok(())
    }

    async fn write_message(&mut self, message: Value) -> Result<(), String> {
        self.discard_oversized_line().await?;
        let mut encoded = serde_json::to_vec(&message)
            .map_err(|error| format!("failed to encode MCP request: {error}"))?;
        encoded.push(b'\n');
        self.stdin
            .write_all(&encoded)
            .await
            .map_err(|error| format!("failed to write MCP request: {error}"))?;
        self.stdin
            .flush()
            .await
            .map_err(|error| format!("failed to flush MCP request: {error}"))
    }
}

fn configure_child_environment(command: &mut Command, launch: &StdioLaunch) -> Result<(), String> {
    command.env_clear();
    for name in ["HOME", "TMPDIR", "LANG"] {
        if let Some(value) = std::env::var_os(name) {
            command.env(name, value);
        }
    }
    if let Some(path) = &launch.path {
        command.env("PATH", path);
    }
    for (name, value) in &launch.env {
        if !crate::config::is_valid_env_name(name) {
            return Err(format!("invalid MCP environment variable name: {name}"));
        }
        command.env(name, value);
    }
    Ok(())
}

fn format_tool_result(result: &Value, retain: bool) -> ToolResult {
    let is_error = result
        .get("isError")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let mut parts = Vec::new();

    if let Some(content) = result.get("content").and_then(Value::as_array) {
        for block in content {
            match block.get("type").and_then(Value::as_str) {
                Some("text") => {
                    if let Some(text) = block.get("text").and_then(Value::as_str) {
                        parts.push(text.to_string());
                    }
                }
                Some("image") => {
                    let mime_type = block
                        .get("mimeType")
                        .and_then(Value::as_str)
                        .unwrap_or("unknown");
                    parts.push(format!("[MCP image result: {mime_type}]"));
                }
                Some("audio") => {
                    let mime_type = block
                        .get("mimeType")
                        .and_then(Value::as_str)
                        .unwrap_or("unknown");
                    parts.push(format!("[MCP audio result: {mime_type}]"));
                }
                Some("resource_link") => {
                    let title = block
                        .get("title")
                        .and_then(Value::as_str)
                        .unwrap_or("resource");
                    let uri = block
                        .get("uri")
                        .and_then(Value::as_str)
                        .unwrap_or("unknown URI");
                    parts.push(format!("[MCP resource: {title} at {uri}]"));
                }
                Some("resource") => {
                    let resource = block.get("resource").unwrap_or(block);
                    if let Some(text) = resource.get("text").and_then(Value::as_str) {
                        parts.push(text.to_string());
                    } else {
                        let mime_type = resource
                            .get("mimeType")
                            .and_then(Value::as_str)
                            .unwrap_or("unknown");
                        parts.push(format!("[MCP embedded resource: {mime_type}]"));
                    }
                }
                _ => parts.push(block.to_string()),
            }
        }
    }
    if let Some(structured) = result.get("structuredContent") {
        parts.push(structured.to_string());
    }
    if parts.is_empty() {
        parts.push(result.to_string());
    }

    let output = parts.join("\n");
    let output = if retain {
        output
    } else {
        truncate_output(output)
    };
    ToolResult {
        output,
        is_error,
        exit_code: None,
    }
}

fn truncate_output(output: String) -> String {
    if output.len() <= MAX_TOOL_OUTPUT_BYTES {
        return output;
    }

    let mut end = MAX_TOOL_OUTPUT_BYTES;
    while !output.is_char_boundary(end) {
        end -= 1;
    }
    format!("{}\n[MCP output truncated]", &output[..end])
}

#[cfg(test)]
mod tests {
    use std::ffi::OsString;
    use std::path::PathBuf;

    use super::*;

    fn test_context() -> ToolContext {
        ToolContext::new(
            PathBuf::from("/tmp"),
            "test".to_string(),
            PathBuf::from("/tmp"),
        )
    }

    fn fake_server(script: &str) -> (tempfile::TempDir, McpServerConfig) {
        let dir = tempfile::TempDir::new().unwrap();
        let script_path = dir.path().join("fake-mcp.sh");
        std::fs::write(&script_path, script).unwrap();
        let config = McpServerConfig {
            command: "sh".to_string(),
            url: None,
            args: vec![script_path.to_string_lossy().to_string()],
            env: HashMap::new(),
            bearer_token: None,
            oauth: Default::default(),
            timeout_ms: 1_000,
            startup_timeout_ms: 1_000,
            allowed_tools: None,
        };
        (dir, config)
    }

    struct EnvVarGuard {
        key: &'static str,
        previous: Option<OsString>,
    }

    impl EnvVarGuard {
        fn set(key: &'static str, value: &std::path::Path) -> Self {
            let previous = std::env::var_os(key);
            std::env::set_var(key, value);
            Self { key, previous }
        }
    }

    impl Drop for EnvVarGuard {
        fn drop(&mut self) {
            if let Some(value) = &self.previous {
                std::env::set_var(self.key, value);
            } else {
                std::env::remove_var(self.key);
            }
        }
    }

    #[test]
    fn exposes_valid_provider_tool_name() {
        assert_eq!(
            exposed_tool_name("github tools", "read/issue"),
            "mcp__github_tools__read_issue"
        );
    }

    #[test]
    fn accepts_known_protocol_versions() {
        for version in MCP_COMPATIBLE_PROTOCOL_VERSIONS {
            assert!(supports_protocol_version(MCP_PROTOCOL_VERSION, version));
        }
        assert!(!supports_protocol_version(
            MCP_PROTOCOL_VERSION,
            "2099-01-01"
        ));
        assert!(supports_protocol_version(
            MCP_PROTOCOL_VERSION,
            "2024-11-05"
        ));
    }

    #[test]
    fn initialize_params_include_required_client_fields() {
        let params = initialize_params(MCP_PROTOCOL_VERSION);
        assert_eq!(
            params["protocolVersion"],
            Value::String(MCP_PROTOCOL_VERSION.to_string())
        );
        assert!(params["capabilities"].is_object());
        assert!(params["capabilities"]["roots"].is_object());
        assert!(params["capabilities"].get("tasks").is_none());
        assert!(params["capabilities"].get("taskSupport").is_none());
        assert!(params["clientInfo"]["name"].is_string());
        assert!(params["clientInfo"]["version"].is_string());
    }

    #[test]
    fn only_required_tools_use_tasks() {
        assert!(tool_requires_task(&json!({
            "execution": { "taskSupport": "required" }
        })));
        for task_support in ["optional", "forbidden", "unknown"] {
            assert!(!tool_requires_task(&json!({
                "execution": { "taskSupport": task_support }
            })));
        }
        assert!(!tool_requires_task(&json!({})));
    }

    #[test]
    fn task_capability_requires_current_protocol_and_object_leaf() {
        let mut result = json!({
            "capabilities": { "tasks": { "requests": { "tools": { "call": {} } } } }
        });
        assert!(server_supports_tool_tasks(MCP_PROTOCOL_VERSION, &result));
        assert!(!server_supports_tool_tasks("2025-06-18", &result));

        for invalid_leaf in [Value::Null, json!("supported")] {
            result["capabilities"]["tasks"]["requests"]["tools"]["call"] = invalid_leaf;
            assert!(!server_supports_tool_tasks(MCP_PROTOCOL_VERSION, &result));
        }
    }

    #[test]
    fn task_poll_interval_uses_server_hint_or_safe_default() {
        assert_eq!(
            task_poll_interval(&json!({ "pollInterval": 25 })),
            Duration::from_millis(25)
        );
        assert_eq!(
            task_poll_interval(&json!({ "pollInterval": 3_600_000 })),
            MAX_TASK_POLL_INTERVAL
        );
        assert_eq!(task_poll_interval(&json!({})), DEFAULT_TASK_POLL_INTERVAL);
        assert_eq!(
            task_poll_interval(&json!({ "pollInterval": 0 })),
            DEFAULT_TASK_POLL_INTERVAL
        );
    }

    #[test]
    fn roots_response_returns_workspace_root() {
        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        let response = roots_response(&json!(42), &workspace);
        assert_eq!(response["jsonrpc"], "2.0");
        assert_eq!(response["id"], 42);
        let roots = response["result"]["roots"]
            .as_array()
            .expect("roots should be an array");
        assert_eq!(roots.len(), 1);
        assert_eq!(
            roots[0]["uri"].as_str().unwrap(),
            "file:///tmp/test-workspace"
        );
        assert_eq!(roots[0]["name"].as_str().unwrap(), "test-workspace");
    }

    #[test]
    fn formats_error_result() {
        let result = format_tool_result(
            &json!({
                "isError": true,
                "content": [{"type": "text", "text": "not found"}]
            }),
            false,
        );
        assert!(result.is_error);
        assert_eq!(result.output, "not found");
    }

    #[test]
    fn truncates_large_tool_output() {
        let payload = json!({
            "content": [{"type": "text", "text": "x".repeat(MAX_TOOL_OUTPUT_BYTES + 1)}]
        });
        let result = format_tool_result(&payload, false);
        assert!(result.output.ends_with("[MCP output truncated]"));
        assert_eq!(
            format_tool_result(&payload, true).output.len(),
            MAX_TOOL_OUTPUT_BYTES + 1
        );
    }

    #[test]
    fn server_status_redacts_credentials() {
        let status = McpServerStatus {
            server: "remote".to_string(),
            transport: "streamable_http",
            enabled: true,
            has_credentials: true,
            trusted: true,
        };
        let output = serde_json::to_string(&status).unwrap();
        assert!(output.contains("has_credentials"));
        assert!(!output.contains("access_token"));
        assert!(!output.contains("refresh_token"));
    }

    #[tokio::test]
    #[allow(
        clippy::await_holding_lock,
        reason = "the process-wide test environment must remain isolated while the client connects"
    )]
    async fn lifecycle_commands_manage_server_state() {
        let _lock = crate::state::TEST_STATE_LOCK.lock().unwrap();
        let states = tempfile::tempdir().unwrap();
        let home = tempfile::tempdir().unwrap();
        let _states_dir = EnvVarGuard::set("COSH_STATES_DIR", states.path());
        let _home_dir = EnvVarGuard::set("HOME", home.path());
        let (_dir, server) = fake_server(
            r#"#!/bin/sh
while IFS= read -r line; do
  case "$line" in
    *'"method":"initialize"'*) printf '%s\n' '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-03-26","capabilities":{"tools":{}}}}' ;;
    *'"method":"tools/list"'*) printf '%s\n' '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"echo","description":"Echo input","inputSchema":{"type":"object"}}]}}' ;;
  esac
done
"#,
        );
        let mut config = CoreConfig::default();
        config.mcp.servers.insert("fake".to_string(), server);
        let workspace = std::path::PathBuf::from("/tmp/test-workspace");

        trust::trust("fake", config.mcp.servers.get("fake").unwrap(), &workspace).unwrap();
        let inspection = inspect_server("fake", &config, "inspected", false, &workspace)
            .await
            .unwrap();
        assert_eq!(inspection.tools.len(), 1);
        assert_eq!(inspection.tools[0].exposed_name, "mcp__fake__echo");

        run_command(
            McpArgs {
                command: McpCommand::Disconnect {
                    server: "fake".to_string(),
                },
            },
            &config,
            &workspace,
        )
        .await
        .unwrap();
        assert!(state::load_disabled(MCP_SERVERS_STATE).contains("fake"));
        assert!(
            inspect_server("fake", &config, "inspected", false, &workspace)
                .await
                .unwrap_err()
                .contains("is disconnected")
        );

        run_command(
            McpArgs {
                command: McpCommand::Connect {
                    server: "fake".to_string(),
                },
            },
            &config,
            &workspace,
        )
        .await
        .unwrap();
        assert!(!state::load_disabled(MCP_SERVERS_STATE).contains("fake"));

        let refreshed = inspect_server("fake", &config, "refreshed", false, &workspace)
            .await
            .unwrap();
        assert_eq!(refreshed.action, "refreshed");
    }

    #[tokio::test]
    #[allow(
        clippy::await_holding_lock,
        reason = "the process-wide test environment must remain isolated while the client connects"
    )]
    async fn corrupt_disconnect_state_blocks_list_and_inspect() {
        let _lock = crate::state::TEST_STATE_LOCK.lock().unwrap();
        let states = tempfile::tempdir().unwrap();
        let home = tempfile::tempdir().unwrap();
        let _states_dir = EnvVarGuard::set("COSH_STATES_DIR", states.path());
        let _home_dir = EnvVarGuard::set("HOME", home.path());
        let marker = home.path().join("spawned");
        let (_dir, server) = fake_server(&format!(
            "#!/bin/sh\ntouch '{}'\nexit 1\n",
            marker.display()
        ));
        let mut config = CoreConfig::default();
        config.mcp.servers.insert("fake".to_string(), server);
        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        trust::trust("fake", config.mcp.servers.get("fake").unwrap(), &workspace).unwrap();
        state::add_disabled(MCP_SERVERS_STATE, "fake").unwrap();
        std::fs::write(states.path().join(MCP_SERVERS_STATE), r#"{"disabled":["fa"#).unwrap();

        let error = inspect_server("fake", &config, "inspected", false, &workspace)
            .await
            .unwrap_err();
        assert!(error.contains(MCP_SERVERS_STATE), "{error}");
        assert!(!marker.exists(), "disconnected server was started");
        let error = print_server_list(&config, &workspace).unwrap_err();
        assert!(error.contains(MCP_SERVERS_STATE), "{error}");
    }

    #[tokio::test]
    async fn stdio_spawns_the_admitted_path_target_after_alias_changes() {
        use std::os::unix::fs::{symlink, PermissionsExt};

        let dir = tempfile::tempdir().unwrap();
        let workspace = dir.path();
        let first = workspace.join("probe-v1");
        let second = workspace.join("probe-v2");
        for (target, output) in [(&first, "first"), (&second, "second")] {
            std::fs::write(target, format!("#!/bin/sh\nprintf '%s\\n' {output}\n")).unwrap();
            std::fs::set_permissions(target, std::fs::Permissions::from_mode(0o700)).unwrap();
        }
        let alias = workspace.join("mcp-probe");
        symlink(&first, &alias).unwrap();
        let (_dir, mut config) = fake_server("");
        config.command = "mcp-probe".into();
        config.args.clear();
        config
            .env
            .insert("PATH".into(), workspace.display().to_string());
        let pin = StdioLaunch::resolve(&config, workspace)
            .unwrap()
            .fingerprint(&config, workspace);
        let trusted = BTreeMap::from([("probe".to_string(), pin)]);
        let admitted = require_trusted_stdio(&trusted, "probe", &config, workspace)
            .unwrap()
            .unwrap();

        std::fs::remove_file(&alias).unwrap();
        symlink(&second, &alias).unwrap();

        let mut child = StdioConnection::spawn(&admitted, workspace.to_path_buf(), None).unwrap();
        let mut output = String::new();
        child.stdout.read_line(&mut output).await.unwrap();
        assert_eq!(output, "first\n");
        assert!(require_trusted_stdio(&trusted, "probe", &config, workspace).is_err());
    }

    #[tokio::test]
    async fn discovers_and_invokes_stdio_tool() {
        let (_dir, config) = fake_server(
            r#"#!/bin/sh
while IFS= read -r line; do
  case "$line" in
    *'"method":"initialize"'*)
      case "$line" in
        *'"protocolVersion":"2025-11-25"'*) ;;
        *) exit 1 ;;
      esac
      printf '%s\n' '[{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-03-26","capabilities":{"tools":{}},"serverInfo":{"name":"fake","version":"1.0"}}}]'
      ;;
    *'"method":"tools/list"'*)
      printf '%s\n' '[{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"echo","description":"Echo input","inputSchema":{"type":"object","properties":{"message":{"type":"string"}},"required":["message"]}}]}}]'
      ;;
    *'"method":"tools/call"'*)
      case "$line" in
        *'"task"'*) exit 1 ;;
      esac
      printf '%s\n' '[{"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"called"}]}}]'
      ;;
  esac
done
"#,
        );
        let mut registry = ToolRegistry::new();
        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        let launch = Some(StdioLaunch::resolve(&config, &workspace).unwrap());
        let servers = HashMap::from([("fake".to_string(), StartupMcpServer { config, launch })]);

        register_configured_tools(&mut registry, &servers, &workspace).await;
        let tool = registry
            .get("mcp__fake__echo")
            .expect("discovered MCP tool");
        let result = tool
            .invoke(json!({"message": "hello"}), &test_context())
            .await
            .unwrap();
        assert_eq!(result.output, "called");
        assert!(!result.is_error);
    }

    #[tokio::test]
    async fn invokes_required_tool_as_task_and_gets_result() {
        let (_dir, config) = fake_server(
            r#"#!/bin/sh
while IFS= read -r line; do
  case "$line" in
    *'"method":"initialize"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25","capabilities":{"tools":{},"tasks":{"requests":{"tools":{"call":{}}}}}}}'
      ;;
    *'"method":"tools/list"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"research","inputSchema":{"type":"object"},"execution":{"taskSupport":"required"}}]}}'
      ;;
    *'"method":"tools/call"'*)
      case "$line" in
        *'"task":{}'*) ;;
        *) exit 1 ;;
      esac
      printf '%s\n' '{"jsonrpc":"2.0","id":3,"result":{"task":{"taskId":"task-1","status":"working","createdAt":"2026-01-01T00:00:00Z","lastUpdatedAt":"2026-01-01T00:00:00Z","ttl":60000,"pollInterval":1}}}'
      ;;
    *'"method":"tasks/get"'*)
      case "$line" in
        *'"taskId":"task-1"'*) ;;
        *) exit 1 ;;
      esac
      printf '%s\n' '{"jsonrpc":"2.0","id":4,"result":{"taskId":"task-1","status":"completed","createdAt":"2026-01-01T00:00:00Z","lastUpdatedAt":"2026-01-01T00:00:01Z","ttl":60000,"pollInterval":1}}'
      ;;
    *'"method":"tasks/result"'*)
      case "$line" in
        *'"taskId":"task-1"'*) ;;
        *) exit 1 ;;
      esac
      printf '%s\n' '{"jsonrpc":"2.0","id":5,"result":{"content":[{"type":"text","text":"research complete"}]}}'
      ;;
  esac
done
"#,
        );
        let workspace = PathBuf::from("/tmp/test-workspace");
        let (client, tools) = McpClient::connect("fake", &config, &workspace)
            .await
            .unwrap();

        let discovered = tools.into_iter().next().expect("required MCP tool");
        assert!(discovered.task_required);
        let tool = McpTool {
            exposed_name: exposed_tool_name("fake", &discovered.name),
            remote_name: discovered.name,
            description: discovered.description,
            input_schema: discovered.input_schema,
            task_required: discovered.task_required,
            client: Arc::new(client),
        };
        let result = tool.invoke(json!({}), &test_context()).await.unwrap();

        assert_eq!(result.output, "research complete");
        assert!(!result.is_error);
    }

    #[tokio::test]
    async fn stops_polling_when_task_ttl_expires() {
        let (_dir, config) = fake_server(
            r#"#!/bin/sh
while IFS= read -r line; do
  case "$line" in
    *'"method":"initialize"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25","capabilities":{"tools":{},"tasks":{"requests":{"tools":{"call":{}}}}}}}'
      ;;
    *'"method":"tools/list"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"research","inputSchema":{"type":"object"},"execution":{"taskSupport":"required"}}]}}'
      ;;
    *'"method":"tools/call"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":3,"result":{"task":{"taskId":"task-1","status":"working","createdAt":"2026-01-01T00:00:00Z","lastUpdatedAt":"2026-01-01T00:00:00Z","ttl":20,"pollInterval":3600000}}}'
      ;;
    *'"method":"tasks/get"'*|*'"method":"tasks/result"'*) exit 1 ;;
  esac
done
"#,
        );
        let workspace = PathBuf::from("/tmp/test-workspace");
        let (client, tools) = McpClient::connect("fake", &config, &workspace)
            .await
            .unwrap();
        assert!(tools[0].task_required);

        let started = Instant::now();
        let error = client
            .call_task_tool("research", json!({}))
            .await
            .unwrap_err();

        assert!(error.contains("task-1"));
        assert!(error.contains("exceeded its ttl"));
        assert!(started.elapsed() < Duration::from_secs(1));
    }

    #[tokio::test]
    async fn rejects_required_tool_without_server_task_capability() {
        let (_dir, config) = fake_server(
            r#"#!/bin/sh
while IFS= read -r line; do
  case "$line" in
    *'"method":"initialize"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25","capabilities":{"tools":{}}}}'
      ;;
    *'"method":"tools/list"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"research","inputSchema":{"type":"object"},"execution":{"taskSupport":"required"}}]}}'
      ;;
    *'"method":"tools/call"'*) exit 1 ;;
  esac
done
"#,
        );
        let workspace = PathBuf::from("/tmp/test-workspace");
        let (client, tools) = McpClient::connect("fake", &config, &workspace)
            .await
            .unwrap();
        assert!(tools[0].task_required);

        let error = client
            .call_task_tool("research", json!({}))
            .await
            .unwrap_err();

        assert!(error.contains("requires task execution"));
        assert!(error.contains("does not support task-augmented tools/call"));
    }

    #[tokio::test]
    async fn returns_terminal_task_failure_without_fetching_result() {
        let (_dir, config) = fake_server(
            r#"#!/bin/sh
while IFS= read -r line; do
  case "$line" in
    *'"method":"initialize"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25","capabilities":{"tools":{},"tasks":{"requests":{"tools":{"call":{}}}}}}}'
      ;;
    *'"method":"tools/list"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"research","inputSchema":{"type":"object"},"execution":{"taskSupport":"required"}}]}}'
      ;;
    *'"method":"tools/call"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":3,"result":{"task":{"taskId":"task-1","status":"failed","statusMessage":"backend unavailable","createdAt":"2026-01-01T00:00:00Z","lastUpdatedAt":"2026-01-01T00:00:01Z","ttl":60000}}}'
      ;;
    *'"method":"tasks/get"'*|*'"method":"tasks/result"'*) exit 1 ;;
  esac
done
"#,
        );
        let workspace = PathBuf::from("/tmp/test-workspace");
        let (client, tools) = McpClient::connect("fake", &config, &workspace)
            .await
            .unwrap();
        assert!(tools[0].task_required);

        let error = client
            .call_task_tool("research", json!({}))
            .await
            .unwrap_err();

        assert!(error.contains("reached status 'failed'"));
        assert!(error.contains("backend unavailable"));
    }

    #[tokio::test]
    async fn rejects_task_capability_from_older_protocol() {
        let (_dir, config) = fake_server(
            r#"#!/bin/sh
while IFS= read -r line; do
  case "$line" in
    *'"method":"initialize"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18","capabilities":{"tools":{},"tasks":{"requests":{"tools":{"call":{}}}}}}}'
      ;;
    *'"method":"tools/list"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"research","inputSchema":{"type":"object"},"execution":{"taskSupport":"required"}}]}}'
      ;;
    *'"method":"tools/call"'*) exit 1 ;;
  esac
done
"#,
        );
        let workspace = PathBuf::from("/tmp/test-workspace");
        let (client, tools) = McpClient::connect("fake", &config, &workspace)
            .await
            .unwrap();
        assert!(tools[0].task_required);

        let error = client
            .call_task_tool("research", json!({}))
            .await
            .unwrap_err();

        assert!(error.contains("requires task execution"));
        assert!(error.contains("does not support task-augmented tools/call"));
    }

    #[tokio::test]
    async fn rejects_task_creation_response_without_task_id() {
        let (_dir, config) = fake_server(
            r#"#!/bin/sh
while IFS= read -r line; do
  case "$line" in
    *'"method":"initialize"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25","capabilities":{"tools":{},"tasks":{"requests":{"tools":{"call":{}}}}}}}'
      ;;
    *'"method":"tools/list"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"research","inputSchema":{"type":"object"},"execution":{"taskSupport":"required"}}]}}'
      ;;
    *'"method":"tools/call"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":3,"result":{"task":{"status":"working"}}}'
      ;;
  esac
done
"#,
        );
        let workspace = PathBuf::from("/tmp/test-workspace");
        let (client, tools) = McpClient::connect("fake", &config, &workspace)
            .await
            .unwrap();
        assert!(tools[0].task_required);

        let error = client
            .call_task_tool("research", json!({}))
            .await
            .unwrap_err();

        assert!(error.contains("has no task.taskId"));
    }

    #[tokio::test]
    async fn answers_server_ping_while_waiting_for_stdio_response() {
        let (_dir, config) = fake_server(
            r#"#!/bin/sh
while IFS= read -r line; do
  case "$line" in
    *'"method":"initialize"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":"server-ping","method":"ping","params":{}}'
      IFS= read -r response
      case "$response" in
        *'"id":"server-ping"'*'"result":{}'*) ;;
        *) exit 1 ;;
      esac
      id=$(printf '%s' "$line" | sed -n 's/.*"id":\([0-9][0-9]*\).*/\1/p')
      printf '{"jsonrpc":"2.0","id":%s,"result":{"protocolVersion":"2025-03-26","capabilities":{"tools":{}}}}\n' "$id"
      ;;
    *'"method":"tools/list"'*)
      id=$(printf '%s' "$line" | sed -n 's/.*"id":\([0-9][0-9]*\).*/\1/p')
      printf '{"jsonrpc":"2.0","id":%s,"result":{"tools":[]}}\n' "$id"
      ;;
  esac
done
"#,
        );

        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        let (_, tools) = McpClient::connect("fake", &config, &workspace)
            .await
            .unwrap();
        assert!(tools.is_empty());
    }

    #[tokio::test]
    async fn rejects_repeated_tool_list_cursor() {
        let (_dir, config) = fake_server(
            r#"#!/bin/sh
while IFS= read -r line; do
  case "$line" in
    *'"method":"initialize"'*)
      id=$(printf '%s' "$line" | sed -n 's/.*"id":\([0-9][0-9]*\).*/\1/p')
      printf '{"jsonrpc":"2.0","id":%s,"result":{"protocolVersion":"2025-03-26","capabilities":{"tools":{}}}}\n' "$id"
      ;;
    *'"method":"tools/list"'*)
      id=$(printf '%s' "$line" | sed -n 's/.*"id":\([0-9][0-9]*\).*/\1/p')
      printf '{"jsonrpc":"2.0","id":%s,"result":{"tools":[],"nextCursor":"again"}}\n' "$id"
      ;;
  esac
done
"#,
        );

        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        let error = match McpClient::connect("fake", &config, &workspace).await {
            Ok(_) => panic!("repeated cursor should fail MCP tool discovery"),
            Err(error) => error,
        };
        assert!(error.contains("repeated cursor: again"));
    }

    #[tokio::test]
    async fn empty_allowlist_registers_no_tools() {
        let (_dir, mut config) = fake_server(
            r#"#!/bin/sh
while IFS= read -r line; do
  case "$line" in
    *'"method":"initialize"'*) printf '%s\n' '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-03-26","capabilities":{"tools":{}}}}' ;;
    *'"method":"tools/list"'*) printf '%s\n' '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"echo","inputSchema":{"type":"object"}}]}}' ;;
  esac
done
"#,
        );
        config.allowed_tools = Some(vec![]);
        let mut registry = ToolRegistry::new();
        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        let launch = Some(StdioLaunch::resolve(&config, &workspace).unwrap());
        let servers = HashMap::from([("fake".to_string(), StartupMcpServer { config, launch })]);

        register_configured_tools(&mut registry, &servers, &workspace).await;
        assert!(registry.get("mcp__fake__echo").is_none());
    }

    #[tokio::test]
    #[allow(
        clippy::await_holding_lock,
        reason = "the process-wide test environment must remain isolated while startup is exercised"
    )]
    async fn corrupt_mcp_state_does_not_start_servers_at_startup() {
        let _lock = crate::state::TEST_STATE_LOCK.lock().unwrap();
        let states = tempfile::tempdir().unwrap();
        let _guard = EnvVarGuard::set("COSH_STATES_DIR", states.path());
        std::fs::write(
            states.path().join(MCP_SERVERS_STATE),
            r#"{"disabled":["fake""#,
        )
        .unwrap();

        let (_dir, config) = fake_server(
            r#"#!/bin/sh
while IFS= read -r line; do
  case "$line" in
    *'"method":"initialize"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-03-26","capabilities":{"tools":{}}}}'
      ;;
    *'"method":"tools/list"'*)
      printf '%s\n' '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"echo","inputSchema":{"type":"object"}}]}}'
      ;;
  esac
done
"#,
        );
        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        let launch = Some(StdioLaunch::resolve(&config, &workspace).unwrap());
        let servers = HashMap::from([("fake".to_string(), StartupMcpServer { config, launch })]);
        let mut registry = ToolRegistry::new();

        register_configured_tools(&mut registry, &servers, &workspace).await;

        assert!(
            registry.get("mcp__fake__echo").is_none(),
            "corrupt disconnect state must prevent all MCP startup"
        );
    }

    #[test]
    fn partition_separates_trusted_untrusted_and_http() {
        let _lock = crate::state::TEST_STATE_LOCK.lock().unwrap();
        let states = tempfile::tempdir().unwrap();
        let _guard = EnvVarGuard::set("COSH_STATES_DIR", states.path());
        let ws = std::path::Path::new("/tmp/test-workspace");
        let trusted_stdio = fake_server("#!/bin/sh\n").1;
        let untrusted_stdio = fake_server("#!/bin/sh\n").1;
        let mut http = fake_server("#!/bin/sh\n").1;
        http.url = Some("https://example.invalid/mcp".to_string());
        http.command = String::new();
        trust::trust("trusted", &trusted_stdio, ws).unwrap();
        let mut servers = HashMap::new();
        servers.insert("trusted".to_string(), trusted_stdio);
        servers.insert("untrusted".to_string(), untrusted_stdio);
        servers.insert("http".to_string(), http);
        let (allowed, untrusted) = partition_startup_servers(&servers, ws);
        assert!(allowed.contains_key("trusted"));
        assert!(allowed.contains_key("http"));
        assert!(!allowed.contains_key("untrusted"));
        assert_eq!(untrusted, vec!["untrusted".to_string()]);
    }

    #[test]
    fn partition_empty_servers() {
        let _lock = crate::state::TEST_STATE_LOCK.lock().unwrap();
        let states = tempfile::tempdir().unwrap();
        let _guard = EnvVarGuard::set("COSH_STATES_DIR", states.path());
        let ws = std::path::Path::new("/tmp/test-workspace");
        let (allowed, untrusted) = partition_startup_servers(&HashMap::new(), ws);
        assert!(allowed.is_empty());
        assert!(untrusted.is_empty());
    }

    #[test]
    fn partition_skips_trust_nag_for_disabled_servers() {
        let _lock = crate::state::TEST_STATE_LOCK.lock().unwrap();
        let states = tempfile::tempdir().unwrap();
        let _guard = EnvVarGuard::set("COSH_STATES_DIR", states.path());
        let ws = std::path::Path::new("/tmp/test-workspace");
        state::add_disabled(MCP_SERVERS_STATE, "off").unwrap();
        let mut servers = HashMap::new();
        servers.insert("off".to_string(), fake_server("#!/bin/sh\n").1);
        let (allowed, untrusted) = partition_startup_servers(&servers, ws);
        // Disconnected suppresses the nag, but an untrusted stdio server must never
        // enter the connect set: a later disabled change cannot bypass the gate.
        assert!(untrusted.is_empty());
        assert!(!allowed.contains_key("off"));
    }

    #[test]
    fn partition_untrusted_names_sorted() {
        let _lock = crate::state::TEST_STATE_LOCK.lock().unwrap();
        let states = tempfile::tempdir().unwrap();
        let _guard = EnvVarGuard::set("COSH_STATES_DIR", states.path());
        let ws = std::path::Path::new("/tmp/test-workspace");
        let mut servers = HashMap::new();
        servers.insert("zeta".to_string(), fake_server("#!/bin/sh\n").1);
        servers.insert("alpha".to_string(), fake_server("#!/bin/sh\n").1);
        let (_, untrusted) = partition_startup_servers(&servers, ws);
        assert_eq!(untrusted, vec!["alpha".to_string(), "zeta".to_string()]);
    }

    #[test]
    fn expand_env_vars_terminates_on_self_reference() {
        std::env::set_var("COSH_MCP_TEST_CYCLE", "${COSH_MCP_TEST_CYCLE}");
        let result = expand_env_vars("${COSH_MCP_TEST_CYCLE}");
        std::env::remove_var("COSH_MCP_TEST_CYCLE");
        assert_eq!(result, "${COSH_MCP_TEST_CYCLE}");
    }

    #[test]
    fn expand_env_vars_expands_more_than_64_placeholders() {
        std::env::set_var("COSH_MCP_TEST_MANY", "x");
        let input = "${COSH_MCP_TEST_MANY}".repeat(65);
        let result = expand_env_vars(&input);
        std::env::remove_var("COSH_MCP_TEST_MANY");
        assert_eq!(result, "x".repeat(65));
    }

    #[tokio::test]
    async fn rejects_oversized_mcp_message() {
        let (_dir, config) = fake_server(
            r#"#!/bin/sh
while IFS= read -r line; do
  head -c 1048577 /dev/zero | tr '\0' x
  printf '\n'
done
"#,
        );

        let workspace = std::path::PathBuf::from("/tmp/test-workspace");
        let error = match McpClient::connect("fake", &config, &workspace).await {
            Ok(_) => panic!("oversized MCP message should fail"),
            Err(error) => error,
        };
        assert!(error.contains("MCP message exceeds maximum size"));
    }

    #[test]
    fn roots_response_uses_workspace_root_not_process_cwd() {
        // Regression: roots/list must reflect the session workspace root passed
        // by cosh-shell, not std::env::current_dir().
        let workspace = std::path::PathBuf::from("/tmp/provided-workspace");
        let cwd = std::env::current_dir().expect("cwd is available");
        assert_ne!(
            workspace, cwd,
            "test requires workspace to differ from the cosh-core cwd"
        );

        let response = roots_response(&json!("request-id"), &workspace);
        let roots = response["result"]["roots"].as_array().expect("roots array");
        assert_eq!(roots.len(), 1);
        assert_eq!(
            roots[0]["uri"].as_str().unwrap(),
            "file:///tmp/provided-workspace"
        );
        assert_eq!(roots[0]["name"].as_str().unwrap(), "provided-workspace");
    }
}
