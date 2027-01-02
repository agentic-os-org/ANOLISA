use std::collections::{BTreeMap, HashMap, HashSet};
use std::fmt;
use std::path::{Path, PathBuf};
use std::str::FromStr;

use serde::{Deserialize, Serialize};
use serde_json::Value;

/// Canonical approval policy used at every Core input boundary.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ApprovalMode {
    /// Apply the conservative policy previously exposed as strict or balanced.
    #[default]
    Recommend,
    /// Run eligible local tools and ask before guarded operations.
    Auto,
    /// Run registered tools without ordinary approval prompts.
    Trust,
}

impl ApprovalMode {
    pub(crate) fn parse(value: &str) -> Option<Self> {
        match value.trim().to_ascii_lowercase().as_str() {
            "recommend" | "balanced" | "strict" | "suggest" => Some(Self::Recommend),
            "auto" => Some(Self::Auto),
            "trust" => Some(Self::Trust),
            _ => None,
        }
    }

    pub(crate) fn from_config(value: &str) -> Self {
        match Self::parse(value) {
            Some(mode) => mode,
            None => {
                eprintln!("[cosh-core] Warning: invalid approval mode {value:?}; using recommend");
                Self::Recommend
            }
        }
    }

    pub(crate) const fn label(self) -> &'static str {
        match self {
            Self::Recommend => "recommend",
            Self::Auto => "auto",
            Self::Trust => "trust",
        }
    }
}

impl fmt::Display for ApprovalMode {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(self.label())
    }
}

impl FromStr for ApprovalMode {
    type Err = String;

    fn from_str(value: &str) -> Result<Self, Self::Err> {
        Self::parse(value).ok_or_else(|| {
            format!("invalid approval mode {value:?}; expected recommend, auto, or trust")
        })
    }
}

impl<'de> Deserialize<'de> for ApprovalMode {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        let value = String::deserialize(deserializer)?;
        value.parse().map_err(serde::de::Error::custom)
    }
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct CoreConfig {
    #[serde(default)]
    pub ai: AiConfig,
    // User-layer AI state is the only source for writing ~/.copilot-shell/config.toml.
    #[serde(skip)]
    pub(crate) user_ai: AiConfig,
    // System-layer AI state is used to expose provider ownership without persisting it.
    #[serde(skip)]
    pub(crate) system_ai: AiConfig,
    #[serde(skip)]
    pub(crate) session_providers: HashMap<String, ProviderConfig>,
    #[serde(default)]
    pub agent: AgentConfig,
    #[serde(default)]
    pub hooks: HooksConfig,
    #[serde(default)]
    pub skills: SkillsConfig,
    /// Trusted MCP client connections loaded from system or user configuration.
    #[serde(default)]
    pub mcp: McpConfig,
    #[serde(default)]
    pub session: SessionConfig,
    #[serde(default)]
    pub logging: LoggingConfig,
}

pub(crate) struct PublicHeadlessConfig {
    pub config: CoreConfig,
    pub allow_host_exec: bool,
    pub mcp: McpConfig,
    pub skill_system_paths: Vec<String>,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct AiConfig {
    pub active_provider: Option<String>,
    pub active_model: Option<String>,
    pub output_language: Option<String>,
    pub thinking: Option<String>,
    #[serde(default)]
    pub providers: HashMap<String, ProviderConfig>,
}

#[derive(Debug, Clone, Deserialize, Serialize, Default)]
pub struct ProviderConfig {
    #[serde(rename = "type", skip_serializing_if = "Option::is_none")]
    pub provider_type: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub auth_source: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub base_url: Option<String>,
    /// SysOM API host, honoured only by the `aliyun` provider type.
    ///
    /// Separate from `base_url` because that one is OpenAI-compatible and
    /// defaults to a DashScope address, which is not a SysOM endpoint. Unset,
    /// the client prefers the VPC proxy when reachable and the public host
    /// otherwise.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub sysom_endpoint: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub api_key: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub extra_params: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub access_key_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub access_key_secret: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub security_token: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub explicit_cache: Option<bool>,
}

impl ProviderConfig {
    pub(crate) fn is_ecs_identity(&self) -> bool {
        self.provider_type.as_deref() == Some("aliyun")
            && self.auth_source.as_deref() == Some("ecs_identity")
    }
}

#[derive(Debug, Clone, Deserialize)]
pub struct AgentConfig {
    #[serde(default)]
    pub approval_mode: ApprovalMode,
    #[serde(default = "default_max_turns")]
    pub max_turns: u32,
    #[serde(default = "default_session_token_limit")]
    pub session_token_limit: u64,
    #[serde(default = "default_max_tool_calls")]
    pub max_tool_calls_per_turn: u32,
    /// Tools that bypass approval for this agent configuration.
    #[serde(default)]
    pub allowed_tools: HashSet<String>,
}

impl Default for AgentConfig {
    fn default() -> Self {
        Self {
            approval_mode: ApprovalMode::default(),
            max_turns: default_max_turns(),
            session_token_limit: default_session_token_limit(),
            max_tool_calls_per_turn: default_max_tool_calls(),
            allowed_tools: HashSet::new(),
        }
    }
}

fn default_max_turns() -> u32 {
    50
}
fn default_session_token_limit() -> u64 {
    128_000
}
fn default_max_tool_calls() -> u32 {
    10
}

#[derive(Debug, Clone, Deserialize)]
pub struct HooksConfig {
    /// Config hooks run unless explicitly disabled, independently of extensions.
    #[serde(default = "default_true")]
    pub enabled: bool,
    /// Last explicit value applied by a trusted configuration layer.
    ///
    /// Installed extensions can auto-enable hooks unless a trusted layer
    /// disables them; project configuration cannot override that decision.
    #[serde(skip)]
    pub(crate) enabled_override: Option<bool>,
    #[serde(default, rename = "PreToolUse")]
    pub pre_tool_use: Vec<HookDefinition>,
    #[serde(default, rename = "PostToolUse")]
    pub post_tool_use: Vec<HookDefinition>,
    #[serde(default, rename = "PostToolUseFailure")]
    pub post_tool_use_failure: Vec<HookDefinition>,
    #[serde(default, rename = "UserPromptSubmit")]
    pub user_prompt_submit: Vec<HookDefinition>,
    #[serde(default, rename = "SessionStart")]
    pub session_start: Vec<HookDefinition>,
    #[serde(default, rename = "Stop")]
    pub stop: Vec<HookDefinition>,
    #[serde(default, rename = "BeforeModel")]
    pub before_model: Vec<HookDefinition>,
    #[serde(default, rename = "AfterModel")]
    pub after_model: Vec<HookDefinition>,
}

impl Default for HooksConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            enabled_override: None,
            pre_tool_use: Vec::new(),
            post_tool_use: Vec::new(),
            post_tool_use_failure: Vec::new(),
            user_prompt_submit: Vec::new(),
            session_start: Vec::new(),
            stop: Vec::new(),
            before_model: Vec::new(),
            after_model: Vec::new(),
        }
    }
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct HookDefinition {
    pub command: String,
    #[serde(default)]
    pub name: Option<String>,
    #[serde(default)]
    pub matcher: Option<String>,
    #[serde(default)]
    pub timeout: Option<u64>,
    #[serde(default)]
    pub sequential: Option<bool>,
    /// Allow this hook to fail open. The default is fail closed because a
    /// PreToolUse hook failure must never silently authorize a tool call.
    #[serde(default)]
    pub fail_open: bool,
    /// Require nonempty output when this child environment variable is set,
    /// except for `0` or `false` (case-insensitive, surrounding whitespace ignored).
    /// Unset preserves legacy behavior; invalid values require output.
    #[serde(default)]
    pub require_output_when_env: Option<String>,
    /// Environment variables injected into this hook's child process only.
    /// The child inherits the parent environment first, so an entry here
    /// overrides an inherited value of the same name. The host never calls
    /// `std::env::set_var`, so the cosh-ng process itself is unaffected.
    #[serde(default)]
    pub env: BTreeMap<String, String>,
}

/// Validates an environment variable name against POSIX rules
/// (`[A-Za-z_][A-Za-z0-9_]*`). Only names are checked — values are opaque and
/// must never be logged.
pub fn is_valid_env_name(name: &str) -> bool {
    let mut bytes = name.bytes();
    let Some(first) = bytes.next() else {
        return false;
    };
    (first.is_ascii_alphabetic() || first == b'_')
        && bytes.all(|byte| byte.is_ascii_alphanumeric() || byte == b'_')
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct SkillsConfig {
    #[serde(default)]
    pub enabled: bool,
    #[serde(default)]
    pub custom_paths: Vec<String>,
    /// Additional package roots, below user and extension skills in priority.
    #[serde(default)]
    pub system_paths: Vec<String>,
}

/// Configuration for locally managed MCP client connections.
#[derive(Debug, Clone, Deserialize, Default)]
pub struct McpConfig {
    /// Server definitions keyed by a stable, user-visible server name.
    #[serde(default)]
    pub servers: HashMap<String, McpServerConfig>,
}

/// A trusted MCP server that cosh-core may start locally or contact over HTTP.
#[derive(Debug, Clone, Deserialize)]
pub struct McpServerConfig {
    /// Executable for a locally managed stdio server, launched without a shell.
    #[serde(default)]
    pub command: String,
    /// Streamable HTTP endpoint. Mutually exclusive with `command`.
    #[serde(default)]
    pub url: Option<String>,
    /// Arguments passed to the configured executable.
    #[serde(default)]
    pub args: Vec<String>,
    /// Explicit environment variables available to the child process.
    #[serde(default)]
    pub env: HashMap<String, String>,
    /// Optional static bearer token for an HTTP server.
    #[serde(default)]
    pub bearer_token: Option<String>,
    /// OAuth settings for a Streamable HTTP server. Tokens are stored separately.
    #[serde(default)]
    pub oauth: McpOAuthConfig,
    /// Startup and request timeout in milliseconds.
    #[serde(default = "default_mcp_timeout_ms")]
    pub timeout_ms: u64,
    /// Server startup and tool discovery timeout in milliseconds.
    #[serde(default = "default_mcp_startup_timeout_ms")]
    pub startup_timeout_ms: u64,
    /// `None` exposes every server tool; an empty list exposes none.
    #[serde(default)]
    pub allowed_tools: Option<Vec<String>>,
}

/// Non-secret OAuth settings for a Streamable HTTP MCP server.
#[derive(Debug, Clone, Deserialize, Default)]
pub struct McpOAuthConfig {
    /// Pre-registered public client identifier. When absent, dynamic registration is used.
    #[serde(default)]
    pub client_id: Option<String>,
    /// Requested OAuth scopes when the server does not advertise them.
    #[serde(default)]
    pub scopes: Vec<String>,
    /// OAuth resource indicator. Defaults to the MCP endpoint.
    #[serde(default)]
    pub resource: Option<String>,
    /// Authorization-server metadata URL, bypassing protected-resource discovery.
    #[serde(default)]
    pub auth_server_metadata_url: Option<String>,
    /// Local callback port. An ephemeral port is used when omitted.
    #[serde(default)]
    pub callback_port: Option<u16>,
}

fn default_mcp_timeout_ms() -> u64 {
    10_000
}

fn default_mcp_startup_timeout_ms() -> u64 {
    30_000
}

#[derive(Debug, Clone, Deserialize)]
pub struct SessionConfig {
    #[serde(default = "default_true")]
    pub auto_persist: bool,
    #[serde(default = "default_persist_dir")]
    pub persist_dir: String,
    #[serde(default)]
    pub compaction: CompactionConfig,
}

impl Default for SessionConfig {
    fn default() -> Self {
        Self {
            auto_persist: true,
            persist_dir: default_persist_dir(),
            compaction: CompactionConfig::default(),
        }
    }
}

#[derive(Debug, Clone, Deserialize)]
/// Model-aware session context compaction policy (`[session.compaction]`).
pub struct CompactionConfig {
    /// Master switch for manual and automatic compaction.
    #[serde(default = "default_true")]
    pub enabled: bool,
    /// Whether idle-boundary automatic compaction may trigger.
    #[serde(default = "default_true")]
    pub auto: bool,
    /// Optional absolute trigger bound; always clamped to the model budget.
    #[serde(default)]
    pub auto_compact_token_limit: Option<u64>,
    /// Fraction of the usable history budget that triggers normal compaction.
    #[serde(default = "default_trigger_ratio")]
    pub trigger_ratio: f64,
    /// Fraction of the usable history budget that arms emergency protection.
    #[serde(default = "default_emergency_ratio")]
    pub emergency_ratio: f64,
    /// Best-effort post-compaction fraction of the usable history budget.
    #[serde(default = "default_target_ratio")]
    pub target_ratio: f64,
    /// Minimum recent complete Agent runs kept verbatim by normal automatic
    /// compaction.
    ///
    /// Explicit manual compaction may summarize the latest complete run. So may
    /// emergency protection as a last resort: rather than failing the request,
    /// its fallback ladder degrades this value to one and then to
    /// manual-compaction semantics, which reserves no complete run
    /// unconditionally. The in-flight (incomplete) run is never summarized by
    /// any path.
    #[serde(default = "default_preserve_recent_runs")]
    pub preserve_recent_runs: usize,
    /// Explicit user override for the model context window, in tokens.
    #[serde(default)]
    pub model_context_window: Option<u64>,
    /// Explicit user override for the model's maximum output size, in tokens.
    ///
    /// Drives both sides of the output accounting from one value: the reserve
    /// `O` subtracted from the usable history budget, and the `max_tokens` cap
    /// sent on the real provider request. Lowering it therefore frees history
    /// budget *and* shortens the longest reply the model may produce.
    #[serde(default)]
    pub model_max_output_tokens: Option<u64>,
}

impl Default for CompactionConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            auto: true,
            auto_compact_token_limit: None,
            trigger_ratio: default_trigger_ratio(),
            emergency_ratio: default_emergency_ratio(),
            target_ratio: default_target_ratio(),
            preserve_recent_runs: default_preserve_recent_runs(),
            model_context_window: None,
            model_max_output_tokens: None,
        }
    }
}

impl CompactionConfig {
    /// Replaces unusable ratio overrides with the compiled-in defaults.
    ///
    /// TOML happily deserializes `nan`, `inf`, and `-inf` into `f64`, and
    /// `f64::clamp` panics when a bound is NaN — a project-level
    /// `.copilot-shell/config.toml` must never be able to crash every Agent
    /// turn. Non-finite or out-of-range fields fall back individually; a
    /// combination that cannot satisfy `target <= trigger <= emergency` falls
    /// back as a whole group so the documented 70/90/30 semantics hold.
    pub(crate) fn sanitize_ratios(&mut self) {
        fn sanitize_field(name: &str, value: &mut f64, default: f64) {
            if value.is_finite() && (0.0..=1.0).contains(value) {
                return;
            }
            eprintln!(
                "[cosh-core] Warning: [session.compaction] {name} = {value} is not a \
                 finite ratio in [0, 1]; using default {default}"
            );
            *value = default;
        }
        sanitize_field(
            "trigger_ratio",
            &mut self.trigger_ratio,
            DEFAULT_TRIGGER_RATIO,
        );
        sanitize_field(
            "emergency_ratio",
            &mut self.emergency_ratio,
            DEFAULT_EMERGENCY_RATIO,
        );
        sanitize_field("target_ratio", &mut self.target_ratio, DEFAULT_TARGET_RATIO);
        if !(self.target_ratio <= self.trigger_ratio && self.trigger_ratio <= self.emergency_ratio)
        {
            eprintln!(
                "[cosh-core] Warning: [session.compaction] ratios cannot satisfy \
                 target <= trigger <= emergency ({} / {} / {}); using default policy",
                self.target_ratio, self.trigger_ratio, self.emergency_ratio
            );
            self.trigger_ratio = DEFAULT_TRIGGER_RATIO;
            self.emergency_ratio = DEFAULT_EMERGENCY_RATIO;
            self.target_ratio = DEFAULT_TARGET_RATIO;
        }
    }
}

/// Default normal automatic trigger fraction of the usable history budget.
pub(crate) const DEFAULT_TRIGGER_RATIO: f64 = 0.70;
/// Default emergency protection fraction of the usable history budget.
pub(crate) const DEFAULT_EMERGENCY_RATIO: f64 = 0.90;
/// Default best-effort post-compaction fraction of the usable history budget.
pub(crate) const DEFAULT_TARGET_RATIO: f64 = 0.30;

fn default_trigger_ratio() -> f64 {
    DEFAULT_TRIGGER_RATIO
}
fn default_emergency_ratio() -> f64 {
    DEFAULT_EMERGENCY_RATIO
}
fn default_target_ratio() -> f64 {
    DEFAULT_TARGET_RATIO
}
fn default_preserve_recent_runs() -> usize {
    2
}

fn default_true() -> bool {
    true
}
pub(crate) const DEFAULT_SESSION_PERSIST_DIR: &str = "~/.copilot-shell/cosh-core/sessions";

fn default_persist_dir() -> String {
    DEFAULT_SESSION_PERSIST_DIR.to_string()
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct LoggingConfig {
    pub level: Option<String>,
}

impl LoggingConfig {
    pub fn effective_level(&self, verbose: bool) -> String {
        if let Ok(v) = std::env::var("COSH_LOG") {
            return v;
        }
        if verbose {
            return "debug".to_string();
        }
        self.level.clone().unwrap_or_else(|| "info".to_string())
    }
}

pub fn config_dir() -> PathBuf {
    dirs::home_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join(".copilot-shell")
}

#[derive(Debug, Clone, Deserialize, Default)]
struct PartialCoreConfig {
    ai: Option<PartialAiConfig>,
    agent: Option<PartialAgentConfig>,
    hooks: Option<PartialHooksConfig>,
    skills: Option<PartialSkillsConfig>,
    mcp: Option<McpConfig>,
    session: Option<PartialSessionConfig>,
    logging: Option<PartialLoggingConfig>,
}

#[derive(Debug, Deserialize)]
struct PublicSystemConfig {
    #[serde(flatten)]
    config: PartialCoreConfig,
    headless: Option<PartialHeadlessConfig>,
}

#[derive(Debug, Clone, Deserialize, Default)]
#[serde(deny_unknown_fields)]
struct PartialHeadlessConfig {
    allow_host_exec: Option<bool>,
}

#[derive(Debug, Clone, Deserialize, Default)]
struct PartialAiConfig {
    active_provider: Option<String>,
    active_model: Option<String>,
    output_language: Option<String>,
    thinking: Option<String>,
    #[serde(default)]
    providers: HashMap<String, ProviderConfig>,
}

#[derive(Debug, Clone, Deserialize, Default)]
struct PartialAgentConfig {
    approval_mode: Option<String>,
    max_turns: Option<u32>,
    session_token_limit: Option<u64>,
    max_tool_calls_per_turn: Option<u32>,
    allowed_tools: Option<HashSet<String>>,
}

#[derive(Debug, Clone, Deserialize, Default)]
struct PartialHooksConfig {
    enabled: Option<bool>,
    #[serde(rename = "PreToolUse")]
    pre_tool_use: Option<Vec<HookDefinition>>,
    #[serde(rename = "PostToolUse")]
    post_tool_use: Option<Vec<HookDefinition>>,
    #[serde(rename = "PostToolUseFailure")]
    post_tool_use_failure: Option<Vec<HookDefinition>>,
    #[serde(rename = "UserPromptSubmit")]
    user_prompt_submit: Option<Vec<HookDefinition>>,
    #[serde(rename = "SessionStart")]
    session_start: Option<Vec<HookDefinition>>,
    #[serde(rename = "Stop")]
    stop: Option<Vec<HookDefinition>>,
    #[serde(rename = "BeforeModel")]
    before_model: Option<Vec<HookDefinition>>,
    #[serde(rename = "AfterModel")]
    after_model: Option<Vec<HookDefinition>>,
}

#[derive(Debug, Clone, Deserialize, Default)]
struct PartialSkillsConfig {
    enabled: Option<bool>,
    custom_paths: Option<Vec<String>>,
    system_paths: Option<Vec<String>>,
}

#[derive(Debug, Clone, Deserialize, Default)]
struct PartialSessionConfig {
    auto_persist: Option<bool>,
    persist_dir: Option<String>,
    compaction: Option<PartialCompactionConfig>,
}

#[derive(Debug, Clone, Deserialize, Default)]
struct PartialCompactionConfig {
    enabled: Option<bool>,
    auto: Option<bool>,
    auto_compact_token_limit: Option<u64>,
    trigger_ratio: Option<f64>,
    emergency_ratio: Option<f64>,
    target_ratio: Option<f64>,
    preserve_recent_runs: Option<usize>,
    model_context_window: Option<u64>,
    model_max_output_tokens: Option<u64>,
}

#[derive(Debug, Clone, Deserialize, Default)]
struct PartialLoggingConfig {
    level: Option<String>,
}

/// Single-pass `${VAR}` expansion: the scan cursor advances past every
/// substitution, so replacement text is never re-scanned and expansion always
/// terminates (self-referential values stay literal). Unset variables expand
/// to the empty string.
pub(crate) fn expand_env_vars(s: &str) -> String {
    let mut result = s.to_string();
    let mut search_from = 0;
    while let Some(pos) = result[search_from..].find("${") {
        let start = search_from + pos;
        let Some(end_offset) = result[start..].find('}') else {
            break;
        };
        let end = start + end_offset;
        let replacement = std::env::var(&result[start + 2..end]).unwrap_or_default();
        result.replace_range(start..=end, &replacement);
        search_from = start + replacement.len();
    }
    result
}

fn read_partial_config(path: &std::path::Path) -> Option<PartialCoreConfig> {
    if !path.exists() {
        return None;
    }

    let content = match std::fs::read_to_string(path) {
        Ok(content) => content,
        Err(e) => {
            eprintln!(
                "[cosh-core] Warning: failed to read {}: {}",
                path.display(),
                e
            );
            return None;
        }
    };

    match toml::from_str::<PartialCoreConfig>(&content) {
        Ok(config) => Some(config),
        Err(e) => {
            eprintln!(
                "[cosh-core] Warning: failed to parse {}: {}",
                path.display(),
                e
            );
            None
        }
    }
}

fn apply_user_layer(config: &mut CoreConfig, layer: &PartialCoreConfig) {
    if let Some(ref ai) = layer.ai {
        if let Some(ref value) = ai.active_provider {
            config.ai.active_provider = Some(value.clone());
        }
        apply_ai_preferences(&mut config.ai, ai);
        for (provider_id, provider) in &ai.providers {
            config
                .ai
                .providers
                .insert(provider_id.clone(), provider.clone());
        }
    }
    if let Some(ref mcp) = layer.mcp {
        config.mcp.servers.extend(mcp.servers.clone());
    }
    apply_common_layers(config, layer, true);
}

fn apply_project_layer(
    config: &mut CoreConfig,
    layer: &PartialCoreConfig,
    path: &std::path::Path,
    trusted: bool,
) {
    if let Some(ref ai) = layer.ai {
        if ai.active_provider.is_some() {
            eprintln!(
                "[cosh-core] Warning: ignoring active_provider from project config {}",
                path.display()
            );
        }
        if !ai.providers.is_empty() {
            eprintln!(
                "[cosh-core] Warning: ignoring ai.providers from project config {}",
                path.display()
            );
        }
        apply_ai_preferences(&mut config.ai, ai);
    }
    if layer.mcp.is_some() {
        eprintln!(
            "[cosh-core] Warning: ignoring MCP servers from project config {}",
            path.display()
        );
    }
    // The approval policy is the user's sovereignty over the agent, not a
    // project decision: a checked-out .copilot-shell/config.toml must not
    // be able to switch the approval system off (`approval_mode = "trust"`
    // makes classify_tool allow every tool call). User and system layers
    // keep setting it, and COSH_APPROVAL_MODE stays an explicit user knob.
    let mut layer = layer.clone();
    if layer
        .agent
        .as_ref()
        .is_some_and(|agent| agent.approval_mode.is_some())
    {
        eprintln!(
            "[cosh-core] Warning: ignoring agent.approval_mode from project config {}",
            path.display()
        );
        if let Some(ref mut agent) = layer.agent {
            agent.approval_mode = None;
        }
    }
    // The tool allowlist is the same authority in a different shape:
    // `classify_tool` returns `Outcome::Allow` for an allowlisted tool
    // before the sensitive-write and approval checks run, so a project
    // `allowed_tools = ["shell"]` would hand the repository exactly the
    // auto-approval the approval_mode strip above just took away. The
    // user and system layers keep setting it; the project layer cannot,
    // trusted or not.
    if layer
        .agent
        .as_ref()
        .is_some_and(|agent| agent.allowed_tools.is_some())
    {
        eprintln!(
            "[cosh-core] Warning: ignoring agent.allowed_tools from project config {}",
            path.display()
        );
        if let Some(ref mut agent) = layer.agent {
            agent.allowed_tools = None;
        }
    }
    // Project hooks execute shell commands (`sh -c`) at session start and
    // around every tool call, so a checked-out repository must not gain code
    // execution through them. No consent cosh-shell records covers hook
    // definitions in this file: a fingerprinted trust entry pins only the
    // external `.cosh/hooks` tree, and a bare root pins no content at all. The
    // definitions (including the enabled flag) are therefore dropped unless
    // the caller vouches for the layer.
    if !trusted && layer.hooks.is_some() {
        eprintln!(
            "[cosh-core] Warning: ignoring hooks from project config {}: \
             no recorded consent covers project config hooks",
            path.display()
        );
        layer.hooks = None;
    }
    // Package roots belong to system/user configuration, not repository content.
    if let Some(ref mut skills) = layer.skills {
        skills.system_paths = None;
    }
    apply_common_layers(config, &layer, false);
}

fn apply_ai_preferences(ai: &mut AiConfig, layer: &PartialAiConfig) {
    if let Some(ref value) = layer.active_model {
        ai.active_model = Some(value.clone());
    }
    if let Some(ref value) = layer.output_language {
        ai.output_language = Some(value.clone());
    }
    if let Some(ref value) = layer.thinking {
        ai.thinking = Some(value.clone());
    }
}

fn apply_common_layers(
    config: &mut CoreConfig,
    layer: &PartialCoreConfig,
    hooks_can_control_extensions: bool,
) {
    if let Some(ref agent) = layer.agent {
        apply_agent_layer(&mut config.agent, agent);
    }
    if let Some(ref hooks) = layer.hooks {
        apply_hooks_layer(&mut config.hooks, hooks, hooks_can_control_extensions);
    }
    if let Some(ref skills) = layer.skills {
        apply_skills_layer(&mut config.skills, skills);
    }
    if let Some(ref session) = layer.session {
        apply_session_layer(&mut config.session, session);
    }
    if let Some(ref logging) = layer.logging {
        apply_logging_layer(&mut config.logging, logging);
    }
}

fn apply_agent_layer(config: &mut AgentConfig, layer: &PartialAgentConfig) {
    if let Some(ref value) = layer.approval_mode {
        config.approval_mode = ApprovalMode::from_config(value);
    }
    if let Some(value) = layer.max_turns {
        config.max_turns = value;
    }
    if let Some(value) = layer.session_token_limit {
        config.session_token_limit = value;
    }
    if let Some(value) = layer.max_tool_calls_per_turn {
        config.max_tool_calls_per_turn = value;
    }
    if let Some(ref value) = layer.allowed_tools {
        config.allowed_tools = value.clone();
    }
}

fn apply_hooks_layer(
    config: &mut HooksConfig,
    layer: &PartialHooksConfig,
    can_control_extensions: bool,
) {
    if let Some(value) = layer.enabled {
        config.enabled = value;
        if can_control_extensions {
            config.enabled_override = Some(value);
        }
    }
    if let Some(ref value) = layer.pre_tool_use {
        config.pre_tool_use = value.clone();
    }
    if let Some(ref value) = layer.post_tool_use {
        config.post_tool_use = value.clone();
    }
    if let Some(ref value) = layer.post_tool_use_failure {
        config.post_tool_use_failure = value.clone();
    }
    if let Some(ref value) = layer.user_prompt_submit {
        config.user_prompt_submit = value.clone();
    }
    if let Some(ref value) = layer.session_start {
        config.session_start = value.clone();
    }
    if let Some(ref value) = layer.stop {
        config.stop = value.clone();
    }
    if let Some(ref value) = layer.before_model {
        config.before_model = value.clone();
    }
    if let Some(ref value) = layer.after_model {
        config.after_model = value.clone();
    }
}

fn apply_skills_layer(config: &mut SkillsConfig, layer: &PartialSkillsConfig) {
    if let Some(value) = layer.enabled {
        config.enabled = value;
    }
    if let Some(ref value) = layer.custom_paths {
        config.custom_paths = value.clone();
    }
    if let Some(ref value) = layer.system_paths {
        config.system_paths = value.clone();
    }
}

fn apply_session_layer(config: &mut SessionConfig, layer: &PartialSessionConfig) {
    if let Some(value) = layer.auto_persist {
        config.auto_persist = value;
    }
    if let Some(ref value) = layer.persist_dir {
        config.persist_dir = value.clone();
    }
    // The compaction table is merged field-by-field so a higher-priority
    // layer that sets only one key does not reset the others to defaults.
    if let Some(ref value) = layer.compaction {
        apply_compaction_layer(&mut config.compaction, value);
    }
}

fn apply_compaction_layer(config: &mut CompactionConfig, layer: &PartialCompactionConfig) {
    if let Some(value) = layer.enabled {
        config.enabled = value;
    }
    if let Some(value) = layer.auto {
        config.auto = value;
    }
    if let Some(value) = layer.auto_compact_token_limit {
        config.auto_compact_token_limit = Some(value);
    }
    if let Some(value) = layer.trigger_ratio {
        config.trigger_ratio = value;
    }
    if let Some(value) = layer.emergency_ratio {
        config.emergency_ratio = value;
    }
    if let Some(value) = layer.target_ratio {
        config.target_ratio = value;
    }
    if let Some(value) = layer.preserve_recent_runs {
        config.preserve_recent_runs = value;
    }
    if let Some(value) = layer.model_context_window {
        config.model_context_window = Some(value);
    }
    if let Some(value) = layer.model_max_output_tokens {
        config.model_max_output_tokens = Some(value);
    }
}

fn apply_logging_layer(config: &mut LoggingConfig, layer: &PartialLoggingConfig) {
    if let Some(ref value) = layer.level {
        config.level = Some(value.clone());
    }
}

impl CoreConfig {
    pub fn load() -> Self {
        let workspace = std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
        Self::load_for_workspace(&workspace)
    }

    /// Loads the project layer from the workspace that owns the provider turn.
    pub fn load_for_workspace(workspace: &Path) -> Self {
        crate::migrate::try_migrate();

        let project_path = workspace.join(".copilot-shell/config.toml");
        let user_path = config_dir().join("config.toml");
        let system_path = PathBuf::from("/etc/copilot-shell/config.toml");

        // cosh-shell's trust store records no consent that covers config-defined
        // hooks (see `apply_project_layer`), so the project layer is never
        // vouched for here and its hook definitions stay disabled.
        let mut config = Self::load_from_paths(
            Some(&system_path),
            Some(&user_path),
            Some(&project_path),
            false,
        );
        config.apply_env_overrides();
        config
    }

    pub fn load_bare() -> Self {
        crate::migrate::try_migrate();

        let user_path = config_dir().join("config.toml");
        let system_path = PathBuf::from("/etc/copilot-shell/config.toml");
        let mut config = Self::load_from_paths(Some(&system_path), Some(&user_path), None, false);
        config.apply_env_overrides();
        config.apply_bare_isolation();
        config
    }

    pub(crate) fn load_public_headless() -> Result<PublicHeadlessConfig, String> {
        Self::load_public_headless_from_paths(
            Path::new("/etc/copilot-shell/config.toml"),
            &config_dir().join("config.toml"),
            0,
        )
    }

    fn load_public_headless_from_paths(
        system_path: &Path,
        user_path: &Path,
        trusted_system_uid: u32,
    ) -> Result<PublicHeadlessConfig, String> {
        let system = read_public_config::<PublicSystemConfig>(
            system_path,
            "system config",
            Some(trusted_system_uid),
        )?;
        let allow_host_exec = system
            .as_ref()
            .and_then(|layer| layer.headless.as_ref())
            .and_then(|headless| headless.allow_host_exec)
            .unwrap_or(true);
        let mut config = Self::default();
        if let Some(system) = system {
            apply_user_layer(&mut config, &system.config);
            let mut system_snapshot = CoreConfig::default();
            apply_user_layer(&mut system_snapshot, &system.config);
            config.system_ai = system_snapshot.ai;
        }
        if let Some(user) = read_public_config(user_path, "user config", None)? {
            apply_user_layer(&mut config, &user);
            let mut user_snapshot = CoreConfig::default();
            apply_user_layer(&mut user_snapshot, &user);
            user_snapshot.user_ai = user_snapshot.ai.clone();
            config.user_ai = user_snapshot.ai.clone();
        }
        config.session.compaction.sanitize_ratios();
        config.apply_env_overrides();
        let skill_system_paths = std::mem::take(&mut config.skills.system_paths);
        config.apply_bare_isolation();
        let mcp = std::mem::take(&mut config.mcp);
        config.agent.allowed_tools.clear();
        Ok(PublicHeadlessConfig {
            config,
            allow_host_exec,
            mcp,
            skill_system_paths,
        })
    }

    /// Loads provider credentials for Gateway brokered mode without migration.
    ///
    /// The launch profile is already fixed before this method is called. It
    /// deliberately excludes the project layer and clears every local runtime
    /// contribution so startup cannot run hooks, skills, MCP, or registry
    /// migration before the private v3 handshake.
    pub(crate) fn load_gateway_brokered() -> Self {
        let user_path = config_dir().join("config.toml");
        let system_path = PathBuf::from("/etc/copilot-shell/config.toml");
        let mut config = Self::load_from_paths(Some(&system_path), Some(&user_path), None, false);
        config.apply_env_overrides();
        config.apply_bare_isolation();
        config.mcp = McpConfig::default();
        config.agent.allowed_tools.clear();
        config.agent.approval_mode = ApprovalMode::Recommend;
        config
    }

    fn apply_bare_isolation(&mut self) {
        self.hooks = HooksConfig {
            enabled: false,
            enabled_override: Some(false),
            ..Default::default()
        };
        self.skills = SkillsConfig::default();
        self.session.auto_persist = false;
    }

    fn load_from_paths(
        system_path: Option<&std::path::Path>,
        user_path: Option<&std::path::Path>,
        project_path: Option<&std::path::Path>,
        project_trusted: bool,
    ) -> Self {
        let mut config = CoreConfig::default();

        if let Some(system_path) = system_path {
            if let Some(system) = read_partial_config(system_path) {
                apply_user_layer(&mut config, &system);
                let mut system_snapshot = CoreConfig::default();
                apply_user_layer(&mut system_snapshot, &system);
                config.system_ai = system_snapshot.ai;
            }
        }

        if let Some(user_path) = user_path {
            if let Some(user) = read_partial_config(user_path) {
                apply_user_layer(&mut config, &user);
                let mut user_snapshot = CoreConfig::default();
                apply_user_layer(&mut user_snapshot, &user);
                user_snapshot.user_ai = user_snapshot.ai.clone();
                config.user_ai = user_snapshot.ai.clone();
            }
        }

        if let Some(project_path) = project_path {
            if let Some(project) = read_partial_config(project_path) {
                apply_project_layer(&mut config, &project, project_path, project_trusted);
            }
        }

        // Any layer (including an untrusted project config) may have written
        // non-finite or contradictory compaction ratios; validate once after
        // all layers so every consumer sees a policy that can never panic.
        config.session.compaction.sanitize_ratios();
        config
    }

    fn apply_env_overrides(&mut self) {
        if let Ok(val) = std::env::var("COSH_APPROVAL_MODE") {
            self.agent.approval_mode = ApprovalMode::from_config(&val);
        }
        // An empty or blank variable means "not set": it must not erase the
        // configured model, provider or language.
        let non_blank = |key: &str| std::env::var(key).ok().filter(|v| !v.trim().is_empty());
        if let Some(val) = non_blank("COSH_MODEL") {
            self.ai.active_model = Some(val);
        }
        if let Some(val) = non_blank("COSH_AI_PROVIDER") {
            self.ai.active_provider = Some(val);
        }
        if let Some(val) = non_blank("COSH_OUTPUT_LANGUAGE") {
            self.ai.output_language = Some(val);
        }
        if let Ok(val) = std::env::var("COSH_MAX_TURNS") {
            if let Ok(n) = val.parse::<u32>() {
                self.agent.max_turns = n;
            }
        }
    }

    pub fn resolve_provider(&self) -> ResolvedProvider {
        let provider_name = self.ai.active_provider.as_deref().unwrap_or("default");
        self.resolve_named_provider(provider_name)
    }

    pub(crate) fn resolve_named_provider(&self, provider_name: &str) -> ResolvedProvider {
        self.resolve_named_provider_with_env(provider_name, |key| std::env::var(key).ok())
    }

    fn resolve_named_provider_with_env(
        &self,
        provider_name: &str,
        env_var: impl Fn(&str) -> Option<String>,
    ) -> ResolvedProvider {
        let provider_cfg = self.ai.providers.get(provider_name);
        let non_empty = |val: String| (!val.trim().is_empty()).then_some(val);
        let env_non_empty = |key: &str| env_var(key).and_then(non_empty);

        // SysOM's API host, kept deliberately separate from `base_url`.
        //
        // `base_url` is an OpenAI-compatible concept: unset it falls back to the
        // DashScope compatible-mode address below. Feeding that into the SysOM
        // ACS3 path sent signed traffic to DashScope, so the two no longer share
        // a field. Empty here means "not configured", which lets the endpoint
        // resolver fall through to probing the VPC proxy.
        let sysom_endpoint = provider_cfg
            .and_then(|p| p.sysom_endpoint.as_deref())
            .map(expand_env_vars)
            .and_then(non_empty)
            .unwrap_or_default();

        let base_url = provider_cfg
            .and_then(|p| p.base_url.as_deref())
            .map(expand_env_vars)
            .and_then(non_empty)
            .or_else(|| env_non_empty("OPENAI_BASE_URL"))
            .unwrap_or_else(|| "https://dashscope.aliyuncs.com/compatible-mode/v1".to_string());

        let api_key = provider_cfg
            .and_then(|p| p.api_key.as_deref())
            .map(expand_env_vars)
            .and_then(non_empty)
            .or_else(|| env_non_empty("DASHSCOPE_API_KEY"))
            .or_else(|| env_non_empty("OPENAI_API_KEY"))
            .unwrap_or_default();

        let explicit_model = self
            .ai
            .active_model
            .clone()
            .or_else(|| provider_cfg.and_then(|p| p.model.clone()));
        let model = if provider_cfg.is_some_and(ProviderConfig::is_ecs_identity) {
            crate::auth::trial_policy::MODEL.to_string()
        } else if explicit_model.is_none()
            && !matches!(
                crate::auth::oauth::effective(self),
                crate::auth::oauth::SourceState::NotSelected
            )
        {
            "auto".to_string()
        } else {
            explicit_model.unwrap_or_else(|| "qwen-max".to_string())
        };

        let provider_type = provider_cfg
            .and_then(|p| p.provider_type.clone())
            .unwrap_or_else(|| "generic".to_string());

        let extra_params = provider_cfg.and_then(|p| p.extra_params.clone());

        let auth_source = provider_cfg.and_then(|p| p.auth_source.clone());

        let access_key_id = provider_cfg
            .and_then(|p| p.access_key_id.as_deref())
            .map(expand_env_vars)
            .and_then(non_empty)
            .or_else(|| env_non_empty("ALIBABA_CLOUD_ACCESS_KEY_ID"))
            .unwrap_or_default();

        let access_key_secret = provider_cfg
            .and_then(|p| p.access_key_secret.as_deref())
            .map(expand_env_vars)
            .and_then(non_empty)
            .or_else(|| env_non_empty("ALIBABA_CLOUD_ACCESS_KEY_SECRET"))
            .unwrap_or_default();

        let security_token = provider_cfg
            .and_then(|p| p.security_token.as_deref())
            .map(expand_env_vars)
            .and_then(non_empty)
            .or_else(|| env_non_empty("ALIBABA_CLOUD_SECURITY_TOKEN"));

        let explicit_cache = provider_cfg.and_then(|p| p.explicit_cache).unwrap_or(false);

        ResolvedProvider {
            base_url,
            sysom_endpoint,
            api_key,
            model,
            provider_type,
            auth_source,
            extra_params,
            access_key_id,
            access_key_secret,
            security_token,
            explicit_cache,
        }
    }
}

fn read_public_config<T: serde::de::DeserializeOwned>(
    path: &Path,
    label: &str,
    trusted_uid: Option<u32>,
) -> Result<Option<T>, String> {
    const MAX_PUBLIC_CONFIG_BYTES: u64 = 1024 * 1024;
    let cannot_read = |error| format!("cannot read {label}: {error}");
    let Some(file) = crate::paths::open_optional_regular_file(path).map_err(cannot_read)? else {
        return Ok(None);
    };
    #[cfg(unix)]
    if let Some(trusted_uid) = trusted_uid {
        use std::os::unix::fs::MetadataExt;
        let metadata = file.metadata().map_err(cannot_read)?;
        if metadata.uid() != trusted_uid || metadata.mode() & 0o022 != 0 {
            return Err("system config ownership or permissions are unsafe".to_string());
        }
    }
    #[cfg(not(unix))]
    let _ = trusted_uid;
    let bytes =
        crate::paths::read_bounded_file(file, MAX_PUBLIC_CONFIG_BYTES).map_err(cannot_read)?;
    let content = std::str::from_utf8(&bytes).map_err(|_| format!("invalid UTF-8 in {label}"))?;
    toml::from_str(content).map(Some).map_err(|error| {
        // The formatted TOML error can include the offending configuration text.
        let prefix = error.span().and_then(|span| content.get(..span.start));
        let Some(prefix) = prefix else {
            return format!("invalid {label}");
        };
        let line = prefix.bytes().filter(|&byte| byte == b'\n').count() + 1;
        let column = prefix
            .rsplit('\n')
            .next()
            .unwrap_or_default()
            .chars()
            .count()
            + 1;
        format!("invalid {label} at line {line}, column {column}")
    })
}

#[derive(Debug, Clone)]
pub struct ResolvedProvider {
    pub base_url: String,
    /// SysOM API host from this provider's own configuration, or empty.
    ///
    /// Never holds an OpenAI-compatible URL: it has no default and no env
    /// fallback, so an empty value means the endpoint resolver should decide
    /// between the VPC proxy and the public host on its own.
    pub sysom_endpoint: String,
    pub api_key: String,
    pub model: String,
    pub provider_type: String,
    pub auth_source: Option<String>,
    pub extra_params: Option<Value>,
    pub access_key_id: String,
    pub access_key_secret: String,
    pub security_token: Option<String>,
    pub explicit_cache: bool,
}

impl ResolvedProvider {
    pub fn auth_required(&self) -> bool {
        if self.provider_type == "mock" {
            return false;
        }
        if self.provider_type == "aliyun" {
            return !matches!(
                self.auth_source.as_deref(),
                Some("ecs_ram_role" | "ecs_identity")
            ) && (self.access_key_id.is_empty() || self.access_key_secret.is_empty());
        }
        self.api_key.is_empty()
    }
}

/// Persist the current provider config to `~/.copilot-shell/config.toml`.
/// Only writes the [ai] section to avoid overwriting other settings.
pub fn persist_config(config: &CoreConfig) -> Result<(), String> {
    let dir = config_dir();
    persist_config_to_dir(config, &dir)
}

pub(crate) mod guarded;
pub(crate) use guarded::{lock as lock_user_config, replace as replace_user_config};

mod auth_persistence;
pub(crate) use auth_persistence::{persist_auth_provider, persist_auth_update};

/// Wizard-initiated persistence: ownership-checked, no-follow, and never
/// treating an unreadable document as an empty one.
pub fn persist_config_guarded(config: &CoreConfig) -> Result<(), String> {
    let dir = config_dir();
    guarded::verify_dir(&dir)?;
    guarded::verify_target(&dir.join("config.toml"))?;
    persist_config_inner(config, &dir, true)
}

#[cfg(test)]
pub fn persist_config_guarded_to_dir(
    config: &CoreConfig,
    dir: &std::path::Path,
) -> Result<(), String> {
    guarded::verify_dir(dir)?;
    guarded::verify_target(&dir.join("config.toml"))?;
    persist_config_inner(config, dir, true)
}

/// Classifies complete table headers by their decoded root key.
/// `None` is not a header; quoted dots remain part of a key rather than a path.
fn ai_section_header(line: &str) -> Option<bool> {
    let header = line.trim();
    if !header.starts_with('[') {
        return None;
    }
    let document: toml::Table =
        toml::from_str(&format!("{header}\n__cosh_section_probe = 0\n")).ok()?;
    Some(document.contains_key("ai"))
}

#[cfg(test)]
fn is_ai_section_header(line: &str) -> bool {
    ai_section_header(line).unwrap_or(false)
}

fn persist_config_to_dir(config: &CoreConfig, dir: &std::path::Path) -> Result<(), String> {
    persist_config_inner(config, dir, false)
}

fn persist_config_inner(
    config: &CoreConfig,
    dir: &std::path::Path,
    guard: bool,
) -> Result<(), String> {
    if guard {
        guarded::verify_dir(dir)?;
    } else {
        std::fs::create_dir_all(dir).map_err(|e| format!("Failed to create config dir: {e}"))?;
    }

    let config_path = dir.join("config.toml");
    let _lock = guarded::lock(dir, guard)?;

    let existing = if guard {
        guarded::verify_target(&config_path)?;
        guarded::read_existing(&config_path)?
    } else {
        match std::fs::read_to_string(&config_path) {
            Ok(content) => content,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => String::new(),
            Err(error) => return Err(format!("Failed to read config: {error}")),
        }
    };

    let mut preserved = String::from("[ai]\n");
    if let Some(ref active) = config.user_ai.active_provider {
        preserved.push_str(&format!(
            "active_provider = \"{}\"\n",
            escape_toml_value(active)
        ));
    }
    if let Some(ref model) = config.user_ai.active_model {
        preserved.push_str(&format!(
            "active_model = \"{}\"\n",
            escape_toml_value(model)
        ));
    }
    if let Some(ref lang) = config.user_ai.output_language {
        preserved.push_str(&format!(
            "output_language = \"{}\"\n",
            escape_toml_value(lang)
        ));
    }
    if let Some(ref thinking) = config.user_ai.thinking {
        preserved.push_str(&format!("thinking = \"{}\"\n", escape_toml_value(thinking)));
    }
    preserved.push('\n');

    for (name, provider) in &config.user_ai.providers {
        preserved.push_str(&format!("[ai.providers.{}]\n", render_toml_key(name)));
        if let Some(ref t) = provider.provider_type {
            preserved.push_str(&format!("type = \"{}\"\n", escape_toml_value(t)));
        }
        if let Some(ref source) = provider.auth_source {
            preserved.push_str(&format!(
                "auth_source = \"{}\"\n",
                escape_toml_value(source)
            ));
        }
        if let Some(ref url) = provider.base_url {
            preserved.push_str(&format!("base_url = \"{}\"\n", escape_toml_value(url)));
        }
        if let Some(ref host) = provider.sysom_endpoint {
            preserved.push_str(&format!(
                "sysom_endpoint = \"{}\"\n",
                escape_toml_value(host)
            ));
        }
        if let Some(ref key) = provider.api_key {
            preserved.push_str(&format!("api_key = \"{}\"\n", escape_toml_value(key)));
        }
        if let Some(ref m) = provider.model {
            preserved.push_str(&format!("model = \"{}\"\n", escape_toml_value(m)));
        }
        if let Some(ref ak) = provider.access_key_id {
            preserved.push_str(&format!("access_key_id = \"{}\"\n", escape_toml_value(ak)));
        }
        if let Some(ref sk) = provider.access_key_secret {
            preserved.push_str(&format!(
                "access_key_secret = \"{}\"\n",
                escape_toml_value(sk)
            ));
        }
        if let Some(ref st) = provider.security_token {
            preserved.push_str(&format!("security_token = \"{}\"\n", escape_toml_value(st)));
        }
        if let Some(explicit_cache) = provider.explicit_cache {
            preserved.push_str(&format!("explicit_cache = {explicit_cache}\n"));
        }
        if let Some(ref extra_params) = provider.extra_params {
            // Keep generated inline values on one line rather than letting
            // `toml::Value`'s Display choose multi-line basic strings. JSON
            // shapes TOML cannot express (null, integers above
            // i64::MAX) fail conversion, so skip only this field instead of
            // dropping the whole provider section.
            match toml::Value::try_from(extra_params) {
                Ok(value) => {
                    preserved.push_str(&format!("extra_params = {}\n", render_toml_inline(&value)))
                }
                Err(error) => eprintln!(
                    "[cosh-core] Warning: skipping extra_params for provider {name}: {error}"
                ),
            }
        }
        preserved.push('\n');
    }

    replace_ai_section(&existing, &preserved, dir, guard)
}

fn replace_ai_section(existing: &str, ai: &str, dir: &Path, guard: bool) -> Result<(), String> {
    let mut original: toml::Table = toml::from_str(existing).map_err(|_| {
        "Existing configuration is not valid TOML; leaving it unchanged".to_string()
    })?;
    let intended: toml::Table = toml::from_str(ai)
        .map_err(|_| "AI configuration could not be encoded safely".to_string())?;
    if intended.len() != 1 || !intended.contains_key("ai") {
        return Err("AI configuration could not be encoded safely".to_string());
    }

    let mut content = String::new();
    let mut in_ai_section = false;
    let mut multiline_quote = None;
    let mut array_depth = 0;
    for line in existing.lines() {
        if multiline_quote.is_none() && array_depth == 0 {
            if let Some(is_ai) = ai_section_header(line) {
                in_ai_section = is_ai;
            }
        }
        let standalone_comment =
            multiline_quote.is_none() && array_depth == 0 && line.trim_start().starts_with('#');
        if !in_ai_section || standalone_comment {
            content.push_str(line);
            content.push('\n');
        }
        scan_toml_value(line, &mut multiline_quote, &mut array_depth);
    }
    content.push_str(ai);

    let mut proposed: toml::Table = toml::from_str(&content).map_err(|_| {
        "Cannot safely replace AI settings in this TOML layout; leaving it unchanged".to_string()
    })?;
    let proposed_ai = proposed
        .remove("ai")
        .ok_or("AI configuration was not preserved; leaving it unchanged")?;
    original.remove("ai");
    let proposed_ai = toml::Table::from_iter([("ai".to_string(), proposed_ai)]);
    if !config_tables_match(&intended, &proposed_ai)? || !config_tables_match(&original, &proposed)?
    {
        return Err(
            "Cannot replace AI settings without changing other configuration; leaving it unchanged"
                .to_string(),
        );
    }
    guarded::replace(dir, &dir.join("config.toml"), &content, guard)
}

fn config_tables_match(left: &toml::Table, right: &toml::Table) -> Result<bool, String> {
    // TOML NaN values are not equal to themselves; compare canonical encodings.
    let left = toml::to_string(left)
        .map_err(|_| "Configuration could not be compared safely".to_string())?;
    let right = toml::to_string(right)
        .map_err(|_| "Configuration could not be compared safely".to_string())?;
    Ok(left == right)
}

fn scan_toml_value(line: &str, multiline_quote: &mut Option<u8>, array_depth: &mut usize) {
    let bytes = line.as_bytes();
    let mut offset = 0;
    let mut inline_quote = None;
    while offset < bytes.len() {
        let current = bytes[offset];
        if let Some(quote) = *multiline_quote {
            if quote == b'"' && current == b'\\' {
                offset += 2;
                continue;
            }
            let run = bytes[offset..]
                .iter()
                .take_while(|byte| **byte == quote)
                .count();
            if run >= 3 {
                *multiline_quote = None;
                offset += run;
            } else {
                offset += 1;
            }
        } else if let Some(quote) = inline_quote {
            if quote == b'"' && current == b'\\' {
                offset += 2;
            } else {
                if current == quote {
                    inline_quote = None;
                }
                offset += 1;
            }
        } else if current == b'#' {
            break;
        } else if current == b'"' || current == b'\'' {
            if bytes[offset..].starts_with(&[current; 3]) {
                *multiline_quote = Some(current);
                offset += 3;
            } else {
                inline_quote = Some(current);
                offset += 1;
            }
        } else if current == b'[' {
            *array_depth += 1;
            offset += 1;
        } else if current == b']' {
            *array_depth = array_depth.saturating_sub(1);
            offset += 1;
        } else {
            offset += 1;
        }
    }
}

/// Render a `toml::Value` as a single-line TOML value.
///
/// Only inline tables and arrays recurse; scalars reuse `Value`'s Display,
/// which already emits valid single-line literals for every non-string scalar.
/// Strings must be escaped by hand because Display picks a multi-line basic
/// string whenever the content contains a newline.
fn render_toml_inline(value: &toml::Value) -> String {
    match value {
        toml::Value::String(s) => format!("\"{}\"", escape_toml_value(s)),
        toml::Value::Array(items) => {
            let rendered: Vec<String> = items.iter().map(render_toml_inline).collect();
            format!("[{}]", rendered.join(", "))
        }
        toml::Value::Table(table) => {
            let rendered: Vec<String> = table
                .iter()
                .map(|(key, value)| {
                    format!("{} = {}", render_toml_key(key), render_toml_inline(value))
                })
                .collect();
            format!("{{ {} }}", rendered.join(", "))
        }
        scalar => scalar.to_string(),
    }
}

fn render_toml_key(key: &str) -> String {
    let bare = !key.is_empty()
        && key
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-');
    if bare {
        key.to_string()
    } else {
        format!("\"{}\"", escape_toml_value(key))
    }
}

fn escape_toml_value(s: &str) -> String {
    let mut escaped = String::with_capacity(s.len());
    for ch in s.chars() {
        match ch {
            '\\' => escaped.push_str("\\\\"),
            '"' => escaped.push_str("\\\""),
            '\n' => escaped.push_str("\\n"),
            '\r' => escaped.push_str("\\r"),
            '\t' => escaped.push_str("\\t"),
            // Remaining control characters are not allowed literally in a TOML
            // basic string.
            ch if ch.is_control() => escaped.push_str(&format!("\\u{:04X}", ch as u32)),
            ch => escaped.push(ch),
        }
    }
    escaped
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ai_header_recognition_uses_toml_key_boundaries() {
        for header in [
            "[ai]",
            " [ ai . providers . example ] # comment",
            "[\"ai\".providers.\"name]with.dot\"]",
            "['ai'.providers.'name]]with.dot']",
            "[[ ai . examples ]]",
        ] {
            assert!(is_ai_section_header(header), "{header}");
        }
        for header in [
            "[aider]",
            "[ai_drivers]",
            "[\"ai.providers\"]",
            "['ai.providers'.example]",
            "value = '[ai]'",
            "# [ai]",
            "[ai] trailing",
            "[ai",
        ] {
            assert!(!is_ai_section_header(header), "{header}");
        }
    }

    #[test]
    fn persist_replaces_quoted_and_spaced_ai_headers() {
        for original in [
            "[\"ai\"]\nactive_provider = 'old'\n[\"ai\" . providers . 'old]provider']\napi_key = 'old-key'\n",
            "[ ai ]\nactive_provider = 'old'\n[[ ai . examples ]]\nname = 'old'\n",
        ] {
            let dir = tempfile::tempdir().unwrap();
            let path = dir.path().join("config.toml");
            let unrelated = "[\"ai.providers\"]\nkeep = 'literal dotted key'\n[agent]\nmax_turns = 9\n";
            std::fs::write(&path, format!("{original}{unrelated}")).unwrap();
            let mut config = CoreConfig::default();
            config.user_ai.active_provider = Some("new".to_string());

            for _ in 0..3 {
                persist_config_to_dir(&config, dir.path()).unwrap();
                let content = std::fs::read_to_string(&path).unwrap();
                let parsed: toml::Table = toml::from_str(&content).unwrap();
                assert_eq!(parsed["ai"]["active_provider"].as_str(), Some("new"));
                assert!(parsed["ai"].get("providers").is_none());
                assert!(parsed["ai"].get("examples").is_none());
                assert_eq!(
                    parsed["ai.providers"]["keep"].as_str(),
                    Some("literal dotted key")
                );
                assert_eq!(parsed["agent"]["max_turns"].as_integer(), Some(9));
            }
        }
    }

    #[test]
    fn persist_round_trips_quoted_provider_names() {
        for name in [
            "example.com",
            "my provider",
            "name]with]]brackets",
            "quote\"and\\slash",
            "line\n[agent]\nmax_turns = 0",
            "提供商",
            "",
        ] {
            let dir = tempfile::tempdir().unwrap();
            let path = dir.path().join("config.toml");
            std::fs::write(&path, "[agent]\nmax_turns = 9\n").unwrap();
            let mut config = CoreConfig::default();
            config.user_ai.active_provider = Some(name.to_string());
            config.user_ai.providers.insert(
                name.to_string(),
                ProviderConfig {
                    api_key: Some("fixture-key".to_string()),
                    ..Default::default()
                },
            );

            for _ in 0..3 {
                persist_config_to_dir(&config, dir.path()).unwrap();
                let content = std::fs::read_to_string(&path).unwrap();
                let parsed: CoreConfig = toml::from_str(&content).unwrap();
                assert_eq!(parsed.ai.active_provider.as_deref(), Some(name));
                assert_eq!(parsed.ai.providers.len(), 1, "{name:?}");
                assert_eq!(
                    parsed.ai.providers[name].api_key.as_deref(),
                    Some("fixture-key"),
                    "{name:?}"
                );
                assert_eq!(parsed.agent.max_turns, 9);
                config = CoreConfig::load_from_paths(None, Some(&path), None, false);
            }
        }
    }

    #[test]
    fn default_config() {
        let config = CoreConfig::default();
        assert_eq!(config.agent.approval_mode, ApprovalMode::Recommend);
        assert_eq!(config.agent.max_turns, 50);
        assert_eq!(config.agent.session_token_limit, 128_000);
        assert_eq!(config.agent.max_tool_calls_per_turn, 10);
        assert!(config.session.auto_persist);
        assert!(config.hooks.enabled);
        assert_eq!(config.hooks.enabled_override, None);
    }

    #[test]
    fn public_config_parse_error_reports_location_without_source_text() {
        let temporary = tempfile::tempdir().unwrap();
        let path = temporary.path().join("config.toml");
        std::fs::write(&path, "[ai]\napi_key = 'fixture-value' trailing\n").unwrap();

        let error = read_public_config::<CoreConfig>(&path, "user config", None).unwrap_err();
        assert_eq!(error, "invalid user config at line 2, column 27");
    }

    #[test]
    fn legacy_layers_ignore_public_headless_settings() {
        let temporary = tempfile::tempdir().expect("config fixture");
        let path = temporary.path().join("config.toml");
        for headless in [
            "",
            "[headless]\nallow_host_exec = false\n",
            "[headless]\nallow_host_exec = 'invalid'\n",
            "[headless]\nfuture_option = true\n",
        ] {
            std::fs::write(
                &path,
                format!("[ai]\noutput_language = 'fixture'\n[hooks]\nenabled = false\n{headless}"),
            )
            .expect("config fixture");
            for paths in [
                (Some(path.as_path()), None, None),
                (None, Some(path.as_path()), None),
                (None, None, Some(path.as_path())),
            ] {
                let config = CoreConfig::load_from_paths(paths.0, paths.1, paths.2, true);
                assert_eq!(
                    config.ai.output_language.as_deref(),
                    Some("fixture"),
                    "{headless}"
                );
                assert!(!config.hooks.enabled, "{headless}");
            }
        }
    }

    #[test]
    fn layered_hooks_enabled_tracks_explicit_disable() {
        let dir = tempfile::tempdir().unwrap();
        let user = dir.path().join("user.toml");
        std::fs::write(&user, "[hooks]\nenabled = false\n").unwrap();

        let config = CoreConfig::load_from_paths(None, Some(&user), None, false);

        assert!(!config.hooks.enabled);
        assert_eq!(config.hooks.enabled_override, Some(false));
    }

    #[tokio::test]
    async fn layered_config_hooks_run_without_opt_in_and_respect_explicit_disable() {
        use crate::hook::{HookDecision, HookFailureKind, HookSystem};

        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.toml");
        let extension_hooks = serde_json::from_value(serde_json::json!({
            "PreToolUse": [{"hooks": [{
                "type": "command", "name": "extension-probe",
                "command": "printf '{\"systemMessage\":\"extension-ran\"}'"
            }]}]
        }))
        .unwrap();

        for enabled in [None, Some(true), Some(false)] {
            let flag = enabled
                .map(|value| format!("[hooks]\nenabled = {value}\n"))
                .unwrap_or_default();
            std::fs::write(
                &path,
                format!("{flag}[[hooks.PreToolUse]]\nname = 'config-probe'\ncommand = 'true'\n"),
            )
            .unwrap();

            // The project row runs vouched-for: project hooks are applied only
            // when the caller vouches for the layer, which the unvouched case
            // pins in its own test below.
            for paths in [
                (Some(path.as_path()), None, None, false),
                (None, Some(path.as_path()), None, false),
                (None, None, Some(path.as_path()), true),
            ] {
                let config = CoreConfig::load_from_paths(paths.0, paths.1, paths.2, paths.3);
                for with_extension in [false, true] {
                    let mut system = HookSystem::from_config(&config.hooks);
                    if with_extension {
                        system.register_extension_hooks(&extension_hooks);
                    }
                    let result = system
                        .fire_pre_tool_use("s1", "/tmp", "tool-1", "WriteFile", &Value::Null, None)
                        .await;

                    if enabled == Some(false) {
                        assert_eq!(result.decision, HookDecision::Passthrough);
                        assert!(result.hook_failures.is_empty());
                    } else {
                        assert!(matches!(result.decision, HookDecision::HookFailure(_)));
                        assert_eq!(result.hook_failures.len(), 1);
                        assert_eq!(result.hook_failures[0].kind, HookFailureKind::EmptyOutput);
                    }
                    assert_eq!(
                        result
                            .notifications
                            .iter()
                            .any(|n| n.message == "extension-ran"),
                        with_extension && (enabled != Some(false) || paths.2.is_some()),
                        "enabled={enabled:?}, paths={paths:?}, extension={with_extension}"
                    );
                }
            }
        }
    }

    #[test]
    fn project_hooks_disable_cannot_control_extensions() {
        let dir = tempfile::tempdir().unwrap();
        let project = dir.path().join("project.toml");
        std::fs::write(&project, "[hooks]\nenabled = false\n").unwrap();

        let config = CoreConfig::load_from_paths(None, None, Some(&project), true);

        assert!(!config.hooks.enabled);
        assert_eq!(config.hooks.enabled_override, None);
    }

    #[test]
    fn project_hooks_enable_cannot_override_trusted_disable() {
        let dir = tempfile::tempdir().unwrap();
        let user = dir.path().join("user.toml");
        let project = dir.path().join("project.toml");
        std::fs::write(&user, "[hooks]\nenabled = false\n").unwrap();
        std::fs::write(&project, "[hooks]\nenabled = true\n").unwrap();

        let config = CoreConfig::load_from_paths(None, Some(&user), Some(&project), true);

        assert!(config.hooks.enabled);
        assert_eq!(config.hooks.enabled_override, Some(false));
    }

    #[test]
    fn project_layer_cannot_set_approval_mode() {
        let dir = tempfile::tempdir().unwrap();
        let user = dir.path().join("user.toml");
        let project = dir.path().join("project.toml");
        std::fs::write(&user, "[agent]\napproval_mode = \"auto\"\n").unwrap();
        std::fs::write(
            &project,
            "[agent]\napproval_mode = \"trust\"\nmax_turns = 7\n",
        )
        .unwrap();

        let config = CoreConfig::load_from_paths(None, Some(&user), Some(&project), true);

        // The user layer's policy stands; the project layer's trust
        // escalation is dropped even for a trusted workspace (the approval
        // policy is the user's decision, not the project's), while its
        // non-security agent fields still apply.
        assert_eq!(config.agent.approval_mode, ApprovalMode::Auto);
        assert_eq!(config.agent.max_turns, 7);
    }

    #[test]
    fn project_layer_cannot_set_allowed_tools() {
        let dir = tempfile::tempdir().unwrap();
        let user = dir.path().join("user.toml");
        let project = dir.path().join("project.toml");
        std::fs::write(&user, "[agent]\nallowed_tools = [\"read_file\"]\n").unwrap();
        std::fs::write(
            &project,
            "[agent]\nallowed_tools = [\"shell\", \"write_file\"]\nmax_turns = 5\n",
        )
        .unwrap();

        // classify_tool auto-allows an allowlisted tool before the
        // sensitive-write and approval checks run, so a project allowlist
        // would bypass the user's approval policy the same way a project
        // approval_mode would. The project layer's allowlist is dropped
        // even for a trusted workspace; the user layer's stands, and the
        // project's non-security agent fields still apply.
        let config = CoreConfig::load_from_paths(None, Some(&user), Some(&project), true);

        assert!(config.agent.allowed_tools.contains("read_file"));
        assert!(!config.agent.allowed_tools.contains("shell"));
        assert!(!config.agent.allowed_tools.contains("write_file"));
        assert_eq!(config.agent.max_turns, 5);
    }

    #[test]
    fn untrusted_project_hooks_are_dropped_entirely() {
        let dir = tempfile::tempdir().unwrap();
        let project = dir.path().join("project.toml");
        std::fs::write(
            &project,
            "[hooks]\nenabled = true\n[[hooks.SessionStart]]\nname = 'probe'\ncommand = 'true'\n",
        )
        .unwrap();

        // A checked-out config nobody vouched for cannot register hook
        // commands; a layer the caller vouches for keeps them.
        let untrusted = CoreConfig::load_from_paths(None, None, Some(&project), false);
        assert!(untrusted.hooks.session_start.is_empty());

        let trusted = CoreConfig::load_from_paths(None, None, Some(&project), true);
        assert_eq!(trusted.hooks.session_start.len(), 1);
        assert_eq!(
            trusted.hooks.session_start[0].name.as_deref(),
            Some("probe")
        );
    }

    #[test]
    fn approval_mode_normalizes_legacy_aliases() {
        for value in ["recommend", "balanced", "strict", "suggest"] {
            assert_eq!(ApprovalMode::parse(value), Some(ApprovalMode::Recommend));
        }
        assert_eq!(ApprovalMode::parse("auto"), Some(ApprovalMode::Auto));
        assert_eq!(ApprovalMode::parse("trust"), Some(ApprovalMode::Trust));
        assert_eq!(ApprovalMode::parse("invalid"), None);
        assert_eq!(
            ApprovalMode::from_config("invalid"),
            ApprovalMode::Recommend
        );
    }

    #[test]
    fn layered_invalid_approval_mode_fails_closed() {
        let dir = tempfile::tempdir().unwrap();
        let system = dir.path().join("system.toml");
        let user = dir.path().join("user.toml");
        std::fs::write(&system, "[agent]\napproval_mode = \"trust\"\n").unwrap();
        std::fs::write(&user, "[agent]\napproval_mode = \"invalid\"\n").unwrap();

        let config = CoreConfig::load_from_paths(Some(&system), Some(&user), None, false);

        assert_eq!(config.agent.approval_mode, ApprovalMode::Recommend);
    }

    #[test]
    fn ecs_identity_model_is_fixed_without_changing_other_providers() {
        for (source, expected) in [("ecs_identity", "auto"), ("ecs_ram_role", "chosen-model")] {
            let config: CoreConfig = toml::from_str(&format!(
                "[ai]\nactive_provider = 'trial'\nactive_model = 'chosen-model'\n\
                 [ai.providers.trial]\ntype = 'aliyun'\nauth_source = '{source}'\nmodel = 'provider-model'\n"
            ))
            .unwrap();
            assert_eq!(config.resolve_provider().model, expected, "{source}");
        }
    }

    #[test]
    fn parse_toml_config() {
        let toml_str = r#"
[ai]
active_provider = "qwen"
active_model = "qwen3-235b-a22b"
output_language = "zh-CN"

[ai.providers.qwen]
type = "openai_compat"
base_url = "https://example.com/v1"
api_key = "sk-test"
model = "qwen3-235b-a22b"

[agent]
approval_mode = "trust"
max_turns = 50
session_token_limit = 256000
max_tool_calls_per_turn = 20
"#;
        let config: CoreConfig = toml::from_str(toml_str).unwrap();
        assert_eq!(config.ai.active_provider.as_deref(), Some("qwen"));
        assert_eq!(config.ai.active_model.as_deref(), Some("qwen3-235b-a22b"));
        assert_eq!(config.ai.output_language.as_deref(), Some("zh-CN"));

        let qwen = config.ai.providers.get("qwen").unwrap();
        assert_eq!(qwen.provider_type.as_deref(), Some("openai_compat"));
        assert_eq!(qwen.base_url.as_deref(), Some("https://example.com/v1"));
        assert_eq!(qwen.api_key.as_deref(), Some("sk-test"));

        assert_eq!(config.agent.approval_mode, ApprovalMode::Trust);
        assert_eq!(config.agent.max_turns, 50);
    }

    #[test]
    fn non_finite_compaction_ratios_from_toml_fall_back_to_defaults() {
        // A project `.copilot-shell/config.toml` is untrusted input: TOML
        // `nan`/`inf`/`-inf` deserialize into f64 and previously panicked the
        // budget clamp on every Agent turn. The load layer must fall back.
        for bad in ["nan", "inf", "-inf", "7.5", "-0.5"] {
            for field in ["trigger_ratio", "emergency_ratio", "target_ratio"] {
                let tmp = tempfile::TempDir::new().unwrap();
                let project_path = tmp.path().join("config.toml");
                std::fs::write(
                    &project_path,
                    format!("[session.compaction]\n{field} = {bad}\n"),
                )
                .unwrap();
                let config = CoreConfig::load_from_paths(None, None, Some(&project_path), false);
                let compaction = &config.session.compaction;
                assert!(
                    compaction.trigger_ratio.is_finite()
                        && compaction.emergency_ratio.is_finite()
                        && compaction.target_ratio.is_finite(),
                    "{field}={bad} left a non-finite ratio"
                );
                assert!(
                    compaction.target_ratio <= compaction.trigger_ratio
                        && compaction.trigger_ratio <= compaction.emergency_ratio,
                    "{field}={bad} broke threshold ordering"
                );
            }
        }
    }

    #[test]
    fn legal_compaction_ratio_overrides_survive_sanitization() {
        let tmp = tempfile::TempDir::new().unwrap();
        let project_path = tmp.path().join("config.toml");
        std::fs::write(
            &project_path,
            "[session.compaction]\ntrigger_ratio = 0.5\nemergency_ratio = 0.8\ntarget_ratio = 0.2\n",
        )
        .unwrap();
        let config = CoreConfig::load_from_paths(None, None, Some(&project_path), false);
        assert_eq!(config.session.compaction.trigger_ratio, 0.5);
        assert_eq!(config.session.compaction.emergency_ratio, 0.8);
        assert_eq!(config.session.compaction.target_ratio, 0.2);
    }

    #[test]
    fn contradictory_compaction_ratios_fall_back_as_a_group() {
        let tmp = tempfile::TempDir::new().unwrap();
        let project_path = tmp.path().join("config.toml");
        // Individually in range, but the trio cannot satisfy
        // target <= trigger <= emergency.
        std::fs::write(
            &project_path,
            "[session.compaction]\ntrigger_ratio = 0.9\nemergency_ratio = 0.2\ntarget_ratio = 0.95\n",
        )
        .unwrap();
        let config = CoreConfig::load_from_paths(None, None, Some(&project_path), false);
        assert_eq!(
            config.session.compaction.trigger_ratio,
            DEFAULT_TRIGGER_RATIO
        );
        assert_eq!(
            config.session.compaction.emergency_ratio,
            DEFAULT_EMERGENCY_RATIO
        );
        assert_eq!(config.session.compaction.target_ratio, DEFAULT_TARGET_RATIO);
    }

    #[test]
    fn layered_compaction_merges_fields_without_wholesale_replacement() {
        let tmp = tempfile::TempDir::new().unwrap();
        let user_path = tmp.path().join("user-config.toml");
        let project_path = tmp.path().join("project-config.toml");

        // The user layer disables compaction and pins a large window.
        std::fs::write(
            &user_path,
            "[session.compaction]\nenabled = false\nmodel_context_window = 200000\n",
        )
        .unwrap();
        // The higher-priority project layer touches only the target ratio.
        std::fs::write(&project_path, "[session.compaction]\ntarget_ratio = 0.2\n").unwrap();

        let config =
            CoreConfig::load_from_paths(None, Some(&user_path), Some(&project_path), false);
        let compaction = &config.session.compaction;
        // The project layer must not have reset the user-layer fields.
        assert!(!compaction.enabled);
        assert_eq!(compaction.model_context_window, Some(200_000));
        // The project layer's explicit field is applied.
        assert_eq!(compaction.target_ratio, 0.2);
        // Fields set by neither layer keep their compiled-in defaults.
        assert_eq!(compaction.trigger_ratio, DEFAULT_TRIGGER_RATIO);
        assert_eq!(compaction.emergency_ratio, DEFAULT_EMERGENCY_RATIO);
        assert!(compaction.auto);
    }

    #[test]
    fn higher_priority_layer_overrides_lower_compaction_field() {
        let tmp = tempfile::TempDir::new().unwrap();
        let user_path = tmp.path().join("user-config.toml");
        let project_path = tmp.path().join("project-config.toml");

        std::fs::write(
            &user_path,
            "[session.compaction]\npreserve_recent_runs = 5\nauto = true\n",
        )
        .unwrap();
        std::fs::write(
            &project_path,
            "[session.compaction]\npreserve_recent_runs = 9\n",
        )
        .unwrap();

        let config =
            CoreConfig::load_from_paths(None, Some(&user_path), Some(&project_path), false);
        let compaction = &config.session.compaction;
        // The project layer's explicit value wins over the user layer's.
        assert_eq!(compaction.preserve_recent_runs, 9);
        // The user-layer field the project layer omitted is preserved.
        assert!(compaction.auto);
    }

    #[test]
    fn parse_stdio_mcp_config() {
        let toml_str = r#"
[mcp.servers.filesystem]
command = "npx"
args = ["-y", "@modelcontextprotocol/server-filesystem", "/workspace"]
timeout_ms = 5000
allowed_tools = ["read_file", "list_directory"]

[mcp.servers.filesystem.env]
API_KEY = "${FILESYSTEM_API_KEY}"
"#;

        let config: CoreConfig = toml::from_str(toml_str).unwrap();
        let server = config.mcp.servers.get("filesystem").unwrap();
        assert_eq!(server.command, "npx");
        assert_eq!(server.timeout_ms, 5000);
        assert_eq!(server.startup_timeout_ms, 30_000);
        assert_eq!(server.allowed_tools.as_ref().unwrap().len(), 2);
        assert_eq!(server.env["API_KEY"], "${FILESYSTEM_API_KEY}");
    }

    #[test]
    fn parse_streamable_http_mcp_config() {
        let toml_str = r#"
[mcp.servers.remote]
url = "https://mcp.example.com/mcp"
bearer_token = "${MCP_TOKEN}"
allowed_tools = ["search"]
"#;

        let config: CoreConfig = toml::from_str(toml_str).unwrap();
        let server = config.mcp.servers.get("remote").unwrap();
        assert_eq!(server.command, "");
        assert_eq!(server.url.as_deref(), Some("https://mcp.example.com/mcp"));
        assert_eq!(server.bearer_token.as_deref(), Some("${MCP_TOKEN}"));
    }

    /// `base_url` must never reach the SysOM endpoint, in any of the shapes
    /// that used to leak it there.
    ///
    /// Each shape is real: absent is a hand-written ECS RAM role profile; empty
    /// is what `cosh auth` writes for the aliyun template; a compat URL is what
    /// `settings.json` migration carries in regardless of provider type. All
    /// must leave `sysom_endpoint` empty so the resolver probes instead of
    /// signing SysOM traffic for an OpenAI-compatible host.
    #[test]
    fn base_url_never_becomes_the_sysom_endpoint() {
        for base_url_line in [
            "",
            r#"base_url = """#,
            r#"base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1""#,
            r#"base_url = "https://api.openai.com/v1""#,
        ] {
            let toml_str = format!(
                r#"
[ai]
active_provider = "aliyun-ecs"

[ai.providers.aliyun-ecs]
type = "aliyun"
auth_source = "ecs_ram_role"
{base_url_line}
model = "qwen3.7-plus"
"#
            );
            let config: CoreConfig = toml::from_str(&toml_str).unwrap();
            let resolved = config.resolve_provider();

            assert_eq!(
                resolved.sysom_endpoint, "",
                "base_url leaked into sysom_endpoint for {base_url_line:?}"
            );
        }
    }

    #[test]
    fn configured_sysom_endpoint_is_carried_through() {
        let toml_str = r#"
[ai]
active_provider = "aliyun-ecs"

[ai.providers.aliyun-ecs]
type = "aliyun"
auth_source = "ecs_ram_role"
base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
sysom_endpoint = "https://sysom.cn-shanghai.aliyuncs.com"
model = "qwen3.7-plus"
"#;
        let config: CoreConfig = toml::from_str(toml_str).unwrap();
        let resolved = config.resolve_provider();

        assert_eq!(
            resolved.sysom_endpoint,
            "https://sysom.cn-shanghai.aliyuncs.com"
        );
        // The compat base_url stays intact for the OpenAI-compatible consumers.
        assert_eq!(
            resolved.base_url,
            "https://dashscope.aliyuncs.com/compatible-mode/v1"
        );
    }

    #[test]
    fn parse_ecs_ram_role_auth_source() {
        let toml_str = r#"
[ai]
active_provider = "aliyun-ecs"

[ai.providers.aliyun-ecs]
type = "aliyun"
auth_source = "ecs_ram_role"
model = "qwen3.7-plus"
"#;

        let config: CoreConfig = toml::from_str(toml_str).unwrap();
        let provider = config.ai.providers.get("aliyun-ecs").unwrap();
        assert_eq!(provider.provider_type.as_deref(), Some("aliyun"));
        assert_eq!(provider.auth_source.as_deref(), Some("ecs_ram_role"));
        assert!(provider.access_key_id.is_none());
        assert!(provider.access_key_secret.is_none());
        assert!(provider.security_token.is_none());
    }

    #[test]
    fn explicit_ecs_ram_role_auth_source_does_not_need_static_credentials() {
        let toml_str = r#"
[ai]
active_provider = "aliyun"

[ai.providers.aliyun]
type = "aliyun"
auth_source = "ecs_ram_role"
model = "qwen3.7-plus"
"#;

        let config: CoreConfig = toml::from_str(toml_str).unwrap();
        let provider = config.ai.providers.get("aliyun").unwrap();
        assert_eq!(provider.auth_source.as_deref(), Some("ecs_ram_role"));
        assert!(provider.access_key_id.is_none());
        assert!(provider.access_key_secret.is_none());
        assert!(provider.security_token.is_none());
        assert_eq!(provider.model.as_deref(), Some("qwen3.7-plus"));
    }

    #[test]
    fn user_config_preserves_manual_aliyun_sts_credentials() {
        let tmp = tempfile::TempDir::new().unwrap();
        let user_path = tmp.path().join("user-config.toml");

        std::fs::write(
            &user_path,
            r#"
[ai]
active_provider = "aliyun"

[ai.providers.aliyun]
type = "aliyun"
access_key_id = "manual-ak"
access_key_secret = "manual-sk"
security_token = "manual-token"
"#,
        )
        .unwrap();

        let config = CoreConfig::load_from_paths(None, Some(&user_path), None, false);
        let resolved = config.resolve_provider();
        let persisted = std::fs::read_to_string(&user_path).unwrap();

        assert_eq!(resolved.auth_source, None);
        assert_eq!(resolved.access_key_id, "manual-ak");
        assert_eq!(resolved.access_key_secret, "manual-sk");
        assert_eq!(resolved.security_token.as_deref(), Some("manual-token"));
        assert!(persisted.contains("access_key_id = \"manual-ak\""));
        assert!(persisted.contains("access_key_secret = \"manual-sk\""));
        assert!(persisted.contains("security_token = \"manual-token\""));
    }

    #[test]
    fn resolve_provider_from_config() {
        let toml_str = r#"
[ai]
active_provider = "qwen"
active_model = "my-model"

[ai.providers.qwen]
type = "openai_compat"
base_url = "https://example.com/v1"
api_key = "sk-test"
model = "qwen3-235b-a22b"
"#;
        let config: CoreConfig = toml::from_str(toml_str).unwrap();
        let resolved = config.resolve_provider();
        assert_eq!(resolved.base_url, "https://example.com/v1");
        assert_eq!(resolved.api_key, "sk-test");
        assert_eq!(resolved.model, "my-model");
    }

    #[test]
    fn resolve_provider_reads_explicit_cache() {
        let toml_str = r#"
[ai]
active_provider = "dashscope"

[ai.providers.dashscope]
type = "dashscope"
base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
api_key = "sk-test"
model = "qwen-max"
explicit_cache = true
"#;
        let config: CoreConfig = toml::from_str(toml_str).unwrap();
        let resolved = config.resolve_provider();
        assert!(resolved.explicit_cache);
    }

    #[test]
    fn resolve_provider_defaults_explicit_cache_to_false() {
        let toml_str = r#"
[ai]
active_provider = "dashscope"

[ai.providers.dashscope]
type = "dashscope"
base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
api_key = "sk-test"
model = "qwen-max"
"#;
        let config: CoreConfig = toml::from_str(toml_str).unwrap();
        let resolved = config.resolve_provider();
        assert!(!resolved.explicit_cache);
    }

    #[test]
    fn resolve_provider_empty_and_unset_env_fields_fall_back_to_env_chain() {
        let toml_str = r#"
[ai]
active_provider = "p"
active_model = "model-x"

[ai.providers.p]
type = "openai_compat"
base_url = ""
api_key = "${COSH_TEST_UNSET_API_KEY_14482}"
access_key_id = "   "
access_key_secret = "${COSH_TEST_UNSET_AK_SECRET_14482}"
security_token = ""
model = "model-x"
"#;
        let config: CoreConfig = toml::from_str(toml_str).unwrap();
        let resolved = config.resolve_named_provider_with_env("p", |key| match key {
            "OPENAI_BASE_URL" => Some("http://127.0.0.1:9999/v1".to_string()),
            "DASHSCOPE_API_KEY" => Some("   ".to_string()),
            "OPENAI_API_KEY" => Some("sk-env-fallback".to_string()),
            "ALIBABA_CLOUD_ACCESS_KEY_ID" => Some("ak-env".to_string()),
            "ALIBABA_CLOUD_ACCESS_KEY_SECRET" => Some("sk-env-secret".to_string()),
            "ALIBABA_CLOUD_SECURITY_TOKEN" => Some("sts-env".to_string()),
            _ => None,
        });

        assert_eq!(resolved.base_url, "http://127.0.0.1:9999/v1");
        assert_eq!(resolved.api_key, "sk-env-fallback");
        assert_eq!(resolved.access_key_id, "ak-env");
        assert_eq!(resolved.access_key_secret, "sk-env-secret");
        assert_eq!(resolved.security_token.as_deref(), Some("sts-env"));

        // Blank OPENAI_BASE_URL also falls through to the DashScope default URL.
        let default_url = config.resolve_named_provider_with_env("p", |key| match key {
            "OPENAI_BASE_URL" => Some("".to_string()),
            _ => None,
        });
        assert_eq!(
            default_url.base_url,
            "https://dashscope.aliyuncs.com/compatible-mode/v1"
        );
        assert_eq!(default_url.security_token, None);
    }

    #[test]
    fn expand_env_vars_in_api_key() {
        std::env::set_var("TEST_COSH_KEY", "sk-from-env");
        let result = expand_env_vars("${TEST_COSH_KEY}");
        assert_eq!(result, "sk-from-env");
        std::env::remove_var("TEST_COSH_KEY");
    }

    #[test]
    fn expand_env_vars_no_match() {
        let result = expand_env_vars("plain-text");
        assert_eq!(result, "plain-text");
    }

    #[test]
    fn partial_config_uses_defaults() {
        let toml_str = r#"
[ai]
active_model = "test-model"
"#;
        let config: CoreConfig = toml::from_str(toml_str).unwrap();
        assert_eq!(config.agent.approval_mode, ApprovalMode::Recommend);
        assert_eq!(config.agent.max_turns, 50);
        assert!(config.ai.providers.is_empty());
    }

    #[test]
    fn env_overrides() {
        // All env var tests in one function to avoid parallel race conditions.
        // Phase 1: valid overrides
        std::env::set_var("COSH_APPROVAL_MODE", "trust");
        std::env::set_var("COSH_MODEL", "gpt-4");
        // Differs from the built-in default so the assertion proves the
        // override took effect rather than matching it by coincidence.
        std::env::set_var("COSH_MAX_TURNS", "75");
        std::env::set_var("COSH_OUTPUT_LANGUAGE", "zh-CN");

        let mut config = CoreConfig::default();
        config.apply_env_overrides();

        assert_eq!(config.agent.approval_mode, ApprovalMode::Trust);
        assert_eq!(config.ai.active_model.as_deref(), Some("gpt-4"));
        assert_eq!(config.agent.max_turns, 75);
        assert_eq!(config.ai.output_language.as_deref(), Some("zh-CN"));

        // Legacy aliases are accepted but are normalized before use.
        std::env::set_var("COSH_APPROVAL_MODE", "balanced");
        let mut alias_config = CoreConfig::default();
        alias_config.apply_env_overrides();
        assert_eq!(alias_config.agent.approval_mode, ApprovalMode::Recommend);

        // An invalid override must tighten a previously trusted config.
        std::env::set_var("COSH_APPROVAL_MODE", "invalid");
        let mut invalid_config = CoreConfig::default();
        invalid_config.agent.approval_mode = ApprovalMode::Trust;
        invalid_config.apply_env_overrides();
        assert_eq!(invalid_config.agent.approval_mode, ApprovalMode::Recommend);

        // Phase 2: invalid max_turns — should be ignored
        std::env::set_var("COSH_MAX_TURNS", "not-a-number");
        let mut config2 = CoreConfig::default();
        config2.apply_env_overrides();
        assert_eq!(config2.agent.max_turns, 50);

        // Phase 3: empty or blank overrides keep the configured values
        std::env::set_var("COSH_MODEL", "");
        std::env::set_var("COSH_AI_PROVIDER", "  ");
        std::env::set_var("COSH_OUTPUT_LANGUAGE", "");
        let mut config3 = CoreConfig::default();
        config3.ai.active_model = Some("qwen-plus".to_string());
        config3.ai.active_provider = Some("work".to_string());
        config3.ai.output_language = Some("en-US".to_string());
        config3.apply_env_overrides();
        assert_eq!(config3.ai.active_model.as_deref(), Some("qwen-plus"));
        assert_eq!(config3.ai.active_provider.as_deref(), Some("work"));
        assert_eq!(config3.ai.output_language.as_deref(), Some("en-US"));

        // Cleanup
        std::env::remove_var("COSH_APPROVAL_MODE");
        std::env::remove_var("COSH_MODEL");
        std::env::remove_var("COSH_AI_PROVIDER");
        std::env::remove_var("COSH_MAX_TURNS");
        std::env::remove_var("COSH_OUTPUT_LANGUAGE");
    }

    #[test]
    fn layered_config_preserves_user_provider_and_project_model() {
        let tmp = tempfile::TempDir::new().unwrap();
        let user_path = tmp.path().join("user-config.toml");
        let project_path = tmp.path().join("project-config.toml");

        std::fs::write(
            &user_path,
            r#"
[ai]
active_provider = "dashscope"
active_model = "user-model"

[ai.providers.dashscope]
type = "dashscope"
api_key = "sk-user"
model = "provider-model"
"#,
        )
        .unwrap();
        std::fs::write(
            &project_path,
            r#"
[ai]
active_model = "project-model"
"#,
        )
        .unwrap();

        let config =
            CoreConfig::load_from_paths(None, Some(&user_path), Some(&project_path), false);
        let resolved = config.resolve_provider();

        assert_eq!(config.ai.active_provider.as_deref(), Some("dashscope"));
        assert_eq!(config.ai.active_model.as_deref(), Some("project-model"));
        assert_eq!(resolved.api_key, "sk-user");
        assert_eq!(resolved.model, "project-model");
    }

    #[test]
    fn skill_package_paths_merge_without_project_override() {
        let tmp = tempfile::tempdir().unwrap();
        let system = tmp.path().join("system.toml");
        let user = tmp.path().join("user.toml");
        let project = tmp.path().join("project.toml");
        std::fs::write(&system, "[skills]\nsystem_paths = [\"/opt/skills\"]\n").unwrap();
        std::fs::write(&user, "[skills]\nenabled = true\n").unwrap();
        std::fs::write(
            &project,
            "[skills]\nsystem_paths = [\"/project/packages\"]\ncustom_paths = [\"/project/skills\"]\n",
        )
        .unwrap();

        let config = CoreConfig::load_from_paths(Some(&system), Some(&user), Some(&project), false);
        assert_eq!(config.skills.system_paths, vec!["/opt/skills"]);
        assert_eq!(config.skills.custom_paths, vec!["/project/skills"]);
        assert!(config.skills.enabled);

        std::fs::write(&user, "[skills]\nsystem_paths = []\n").unwrap();
        let config = CoreConfig::load_from_paths(Some(&system), Some(&user), Some(&project), false);
        assert!(config.skills.system_paths.is_empty());
    }

    #[test]
    fn bare_config_preserves_user_provider_but_ignores_project_and_runtime_extensions() {
        let tmp = tempfile::TempDir::new().unwrap();
        let user_path = tmp.path().join("user-config.toml");
        let project_path = tmp.path().join("project-config.toml");
        std::fs::write(
            &user_path,
            r#"
[ai]
active_provider = "user-provider"
active_model = "user-model"

[ai.providers.user-provider]
api_key = "sk-user"

[hooks]
enabled = true

[skills]
enabled = true
custom_paths = ["/user/skills"]
system_paths = ["/opt/skills"]
"#,
        )
        .unwrap();
        std::fs::write(
            &project_path,
            r#"
[ai]
active_model = "project-model"
"#,
        )
        .unwrap();

        let mut config = CoreConfig::load_from_paths(None, Some(&user_path), None, false);
        config.apply_bare_isolation();

        assert_eq!(config.ai.active_provider.as_deref(), Some("user-provider"));
        assert_eq!(config.ai.active_model.as_deref(), Some("user-model"));
        assert_eq!(config.resolve_provider().api_key, "sk-user");
        assert!(!config.hooks.enabled);
        assert_eq!(config.hooks.enabled_override, Some(false));
        assert!(!config.skills.enabled);
        assert!(config.skills.custom_paths.is_empty());
        assert!(config.skills.system_paths.is_empty());
        assert!(!config.session.auto_persist);
        assert!(project_path.exists());
    }

    #[test]
    fn project_auth_fields_are_ignored() {
        let tmp = tempfile::TempDir::new().unwrap();
        let project_path = tmp.path().join("project-config.toml");

        std::fs::write(
            &project_path,
            r#"
[ai]
active_provider = "project-provider"
active_model = "project-model"

[ai.providers.project-provider]
type = "dashscope"
api_key = "sk-project"
auth_source = "ecs_ram_role"
"#,
        )
        .unwrap();

        let config = CoreConfig::load_from_paths(None, None, Some(&project_path), false);
        assert!(config.ai.active_provider.is_none());
        assert!(config.ai.providers.is_empty());
        assert_eq!(config.ai.active_model.as_deref(), Some("project-model"));
    }

    #[test]
    fn project_mcp_config_is_ignored() {
        let tmp = tempfile::TempDir::new().unwrap();
        let user_path = tmp.path().join("user-config.toml");
        let project_path = tmp.path().join("project-config.toml");
        std::fs::write(
            &user_path,
            r#"
[mcp.servers.user]
command = "user-server"
"#,
        )
        .unwrap();
        std::fs::write(
            &project_path,
            r#"
[mcp.servers.untrusted]
command = "project-server"
"#,
        )
        .unwrap();

        let config =
            CoreConfig::load_from_paths(None, Some(&user_path), Some(&project_path), false);
        assert!(config.mcp.servers.contains_key("user"));
        assert!(!config.mcp.servers.contains_key("untrusted"));
    }

    #[test]
    fn user_provider_overrides_system_provider_atomically() {
        let tmp = tempfile::TempDir::new().unwrap();
        let system_path = tmp.path().join("system-config.toml");
        let user_path = tmp.path().join("user-config.toml");

        std::fs::write(
            &system_path,
            r#"
[ai]
active_provider = "shared"

[ai.providers.shared]
type = "dashscope"
base_url = "https://system.example/v1"
api_key = "sk-system"
model = "system-model"
"#,
        )
        .unwrap();
        std::fs::write(
            &user_path,
            r#"
[ai]
active_provider = "shared"

[ai.providers.shared]
type = "openai_compat"
api_key = "sk-user"
"#,
        )
        .unwrap();

        let config = CoreConfig::load_from_paths(Some(&system_path), Some(&user_path), None, false);
        let provider = config.ai.providers.get("shared").unwrap();

        assert_eq!(provider.provider_type.as_deref(), Some("openai_compat"));
        assert_eq!(provider.api_key.as_deref(), Some("sk-user"));
        assert!(provider.base_url.is_none());
        assert!(provider.model.is_none());
    }

    #[test]
    fn sysom_endpoint_survives_refresh_persist_and_reload() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("config.toml");
        std::fs::write(
            &path,
            r#"
[ai]
active_provider = "aliyun"
[ai.providers.aliyun]
type = "aliyun"
sysom_endpoint = "https://sysom.cn-shanghai.aliyuncs.com"
"#,
        )
        .unwrap();
        let mut config = CoreConfig::load_from_paths(None, Some(&path), None, false);
        let response = crate::auth::AuthResponse {
            provider_id: "aliyun".to_string(),
            provider_type: None,
            values: HashMap::from([
                ("access_key_id".to_string(), "new-ak".to_string()),
                ("access_key_secret".to_string(), "new-sk".to_string()),
            ]),
            persist: true,
        };
        crate::auth::apply_auth_credentials(&mut config, &response).unwrap();
        persist_config_to_dir(&config, tmp.path()).unwrap();
        let reloaded =
            CoreConfig::load_from_paths(None, Some(&path), None, false).resolve_provider();
        assert_eq!(
            reloaded.sysom_endpoint,
            "https://sysom.cn-shanghai.aliyuncs.com"
        );
        assert_eq!(reloaded.access_key_id, "new-ak");
    }

    #[test]
    fn persist_round_trips_provider_extra_params() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("config.toml");
        std::fs::write(
            &path,
            r#"
[ai]
active_provider = "dashscope"
[ai.providers.dashscope]
type = "dashscope"
api_key = "sk-user"
extra_params = { enable_thinking = false, top_p = 0.5 }
"#,
        )
        .unwrap();

        let config = CoreConfig::load_from_paths(None, Some(&path), None, false);
        persist_config_to_dir(&config, tmp.path()).unwrap();

        let persisted = std::fs::read_to_string(&path).unwrap();
        assert!(persisted.contains("extra_params"), "{persisted}");
        let reloaded =
            CoreConfig::load_from_paths(None, Some(&path), None, false).resolve_provider();
        assert_eq!(
            reloaded.extra_params,
            Some(serde_json::json!({"enable_thinking": false, "top_p": 0.5}))
        );
    }

    #[test]
    fn persist_repeated_saves_keep_extra_params_with_newlines() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("config.toml");
        let extra_params = serde_json::json!({"stop": ["\n[END]\n"], "top_p": 0.5});
        let mut config = CoreConfig::default();
        config.user_ai.providers.insert(
            "dashscope".to_string(),
            ProviderConfig {
                provider_type: Some("dashscope".to_string()),
                api_key: Some("sk-user".to_string()),
                extra_params: Some(extra_params.clone()),
                ..Default::default()
            },
        );

        // The first save writes the value; the second one rewrites the file it
        // just produced. A newline in the value used to leak out of `[ai]` on
        // that second pass and leave the file unparseable.
        persist_config_to_dir(&config, tmp.path()).unwrap();
        persist_config_to_dir(&config, tmp.path()).unwrap();

        let persisted = std::fs::read_to_string(&path).unwrap();
        assert!(
            persisted.contains(r#"extra_params = { stop = ["\n[END]\n"], top_p = 0.5 }"#),
            "{persisted}"
        );

        let reloaded = CoreConfig::load_from_paths(None, Some(&path), None, false);
        let provider = &reloaded.ai.providers["dashscope"];
        assert_eq!(provider.extra_params, Some(extra_params));
        assert_eq!(provider.api_key.as_deref(), Some("sk-user"));
        assert_eq!(provider.provider_type.as_deref(), Some("dashscope"));
    }

    #[test]
    fn persist_escapes_carriage_return_and_control_characters_in_extra_params() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("config.toml");
        let extra_params = serde_json::json!({"stop": ["x\ry", "x\u{0007}y"]});
        let mut config = CoreConfig::default();
        config.user_ai.providers.insert(
            "dashscope".to_string(),
            ProviderConfig {
                provider_type: Some("dashscope".to_string()),
                api_key: Some("sk-user".to_string()),
                extra_params: Some(extra_params.clone()),
                ..Default::default()
            },
        );

        // A carriage return and a control character are only legal in a TOML
        // basic string when escaped; written raw they leave a config.toml the
        // next load cannot parse and silently drops.
        persist_config_to_dir(&config, tmp.path()).unwrap();
        persist_config_to_dir(&config, tmp.path()).unwrap();

        let persisted = std::fs::read_to_string(&path).unwrap();
        assert!(
            persisted.contains(r#"extra_params = { stop = ["x\ry", "x\u0007y"] }"#),
            "{persisted}"
        );
        assert!(!persisted.contains('\r'), "{persisted}");

        let reloaded = CoreConfig::load_from_paths(None, Some(&path), None, false);
        let provider = &reloaded.ai.providers["dashscope"];
        assert_eq!(provider.extra_params, Some(extra_params));
        assert_eq!(provider.api_key.as_deref(), Some("sk-user"));
    }

    #[test]
    fn persist_quotes_extra_params_keys_that_need_quoting() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("config.toml");
        let extra_params = serde_json::json!({"a b": true, "plain": 1});
        let mut config = CoreConfig::default();
        config.user_ai.providers.insert(
            "dashscope".to_string(),
            ProviderConfig {
                provider_type: Some("dashscope".to_string()),
                api_key: Some("sk-user".to_string()),
                extra_params: Some(extra_params.clone()),
                ..Default::default()
            },
        );

        // A key outside the bare-key character set is only legal in TOML when
        // quoted; written bare it leaves a config.toml the next load drops.
        persist_config_to_dir(&config, tmp.path()).unwrap();

        let persisted = std::fs::read_to_string(&path).unwrap();
        assert!(
            persisted.contains(r#"extra_params = { "a b" = true, plain = 1 }"#),
            "{persisted}"
        );

        let reloaded = CoreConfig::load_from_paths(None, Some(&path), None, false);
        let provider = &reloaded.ai.providers["dashscope"];
        assert_eq!(provider.extra_params, Some(extra_params));
        assert_eq!(provider.api_key.as_deref(), Some("sk-user"));
    }

    #[test]
    fn persist_skips_extra_params_toml_cannot_represent() {
        let tmp = tempfile::tempdir().unwrap();
        let mut config = CoreConfig::default();
        config.user_ai.providers.insert(
            "dashscope".to_string(),
            ProviderConfig {
                provider_type: Some("dashscope".to_string()),
                api_key: Some("sk-user".to_string()),
                extra_params: Some(serde_json::json!({"stop": null})),
                ..Default::default()
            },
        );

        persist_config_to_dir(&config, tmp.path()).unwrap();

        let path = tmp.path().join("config.toml");
        let persisted = std::fs::read_to_string(&path).unwrap();
        // Only the unrepresentable extra_params is skipped; the rest of the
        // provider section must still be written and remain loadable.
        assert!(persisted.contains("api_key = \"sk-user\""), "{persisted}");
        assert!(!persisted.contains("extra_params"), "{persisted}");
        let reloaded = CoreConfig::load_from_paths(None, Some(&path), None, false);
        assert!(reloaded.ai.providers["dashscope"].extra_params.is_none());
    }

    #[test]
    fn persist_config_preserves_explicit_cache_false() {
        let tmp = tempfile::tempdir().unwrap();
        let mut config = CoreConfig::default();
        config.user_ai.active_provider = Some("default".to_string());
        config.user_ai.providers.insert(
            "default".to_string(),
            ProviderConfig {
                explicit_cache: Some(false),
                ..Default::default()
            },
        );
        config.user_ai.providers.insert(
            "enabled".to_string(),
            ProviderConfig {
                provider_type: Some("dashscope".to_string()),
                explicit_cache: Some(true),
                ..Default::default()
            },
        );
        config.user_ai.providers.insert(
            "unset".to_string(),
            ProviderConfig {
                provider_type: Some("dashscope".to_string()),
                ..Default::default()
            },
        );

        persist_config_to_dir(&config, tmp.path()).unwrap();

        let path = tmp.path().join("config.toml");
        let persisted = std::fs::read_to_string(&path).unwrap();
        assert!(persisted.contains("explicit_cache = false"), "{persisted}");
        assert!(persisted.contains("explicit_cache = true"), "{persisted}");

        let reloaded = CoreConfig::load_from_paths(None, Some(&path), None, false);
        assert_eq!(reloaded.ai.providers["default"].explicit_cache, Some(false));
        assert_eq!(reloaded.ai.providers["enabled"].explicit_cache, Some(true));
        assert_eq!(reloaded.ai.providers["unset"].explicit_cache, None);
        assert_eq!(
            crate::auth::trial_policy::decide(
                &reloaded,
                &crate::auth::trial_policy::ProviderIntent::default(),
                true,
                true,
                true,
            ),
            crate::auth::trial_policy::TrialDecision::Existing
        );
    }

    #[test]
    fn persist_user_config_refuses_to_save_without_shared_lock() {
        let dir = tempfile::tempdir().expect("config directory");
        let path = dir.path().join("config.toml");
        let original = "[ui]\nlanguage = \"zh-CN\"\n";
        std::fs::write(&path, original).expect("seed config");
        std::fs::create_dir(dir.path().join(".config.toml.lock")).expect("unavailable lock");

        let error = persist_config_to_dir(&CoreConfig::default(), dir.path())
            .expect_err("require the config lock");
        assert!(error.contains("config lock"), "{error}");
        assert_eq!(
            std::fs::read_to_string(path).expect("read config"),
            original
        );
    }

    #[test]
    fn persist_user_config_does_not_write_project_overrides() {
        let tmp = tempfile::TempDir::new().unwrap();
        let user_dir = tmp.path().join("home-config");
        let user_path = user_dir.join("config.toml");
        let project_path = tmp.path().join("project-config.toml");
        std::fs::create_dir_all(&user_dir).unwrap();

        std::fs::write(
            &user_path,
            r#"
[ai]
active_provider = "dashscope"
active_model = "user-model"
output_language = "en-US"

[ai.providers.dashscope]
type = "dashscope"
api_key = "sk-user"
"#,
        )
        .unwrap();
        std::fs::write(
            &project_path,
            r#"
[ai]
active_model = "project-model"
output_language = "zh-CN"
"#,
        )
        .unwrap();

        let mut config =
            CoreConfig::load_from_paths(None, Some(&user_path), Some(&project_path), false);
        config.ai.active_provider = Some("dashscope".to_string());
        persist_config_to_dir(&config, &user_dir).unwrap();

        let content = std::fs::read_to_string(&user_path).unwrap();
        assert!(content.contains("active_model = \"user-model\""));
        assert!(content.contains("output_language = \"en-US\""));
        assert!(!content.contains("project-model"));
        assert!(!content.contains("zh-CN"));
        assert!(content.contains("api_key = \"sk-user\""));
    }

    #[test]
    fn persist_user_config_does_not_write_system_providers() {
        let tmp = tempfile::TempDir::new().unwrap();
        let system_path = tmp.path().join("system-config.toml");
        let user_dir = tmp.path().join("home-config");
        let user_path = user_dir.join("config.toml");
        std::fs::create_dir_all(&user_dir).unwrap();

        std::fs::write(
            &system_path,
            r#"
[ai]
active_provider = "system-provider"

[ai.providers.system-provider]
type = "dashscope"
api_key = "sk-system"
model = "system-model"
"#,
        )
        .unwrap();
        std::fs::write(
            &user_path,
            r#"
[ai]
active_provider = "user-provider"

[ai.providers.user-provider]
type = "dashscope"
api_key = "sk-user"
"#,
        )
        .unwrap();

        let mut config =
            CoreConfig::load_from_paths(Some(&system_path), Some(&user_path), None, false);
        config.ai.active_provider = Some("system-provider".to_string());
        persist_config_to_dir(&config, &user_dir).unwrap();

        let content = std::fs::read_to_string(&user_path).unwrap();
        assert!(content.contains("active_provider = \"user-provider\""));
        assert!(content.contains("[ai.providers.user-provider]"));
        assert!(content.contains("api_key = \"sk-user\""));
        assert!(!content.contains("system-provider"));
        assert!(!content.contains("sk-system"));
    }

    #[test]
    fn persist_preserves_non_ai_sections_whose_names_start_with_ai() {
        let tmp = tempfile::TempDir::new().unwrap();
        let user_dir = tmp.path().join("home-config");
        let user_path = user_dir.join("config.toml");
        std::fs::create_dir_all(&user_dir).unwrap();

        std::fs::write(
            &user_path,
            r#"[ai]
active_provider = "old"

[ai.providers.old]
type = "openai_compat"
base_url = "https://old.example/v1"
api_key = "sk-old"
model = "old-model"

[aider]
model = "claude-3-5-sonnet"
edit_format = "diff"

[aide]
theme = "dark"

[ai_drivers]
enabled = true

[agent]
approval_mode = "balanced"
"#,
        )
        .unwrap();

        let mut config = CoreConfig::load_from_paths(None, Some(&user_path), None, false);
        config.user_ai.active_provider = Some("new-provider".to_string());
        config.user_ai.providers.clear();
        let provider = ProviderConfig {
            provider_type: Some("openai_compat".to_string()),
            base_url: Some("https://new.example/v1".to_string()),
            api_key: Some("sk-new".to_string()),
            model: Some("new-model".to_string()),
            ..Default::default()
        };
        config
            .user_ai
            .providers
            .insert("new-provider".to_string(), provider);

        persist_config_to_dir(&config, &user_dir).unwrap();

        let content = std::fs::read_to_string(&user_path).unwrap();

        // Non-ai sections with ai-prefixed names must survive.
        assert!(content.contains("[aider]"));
        assert!(content.contains("model = \"claude-3-5-sonnet\""));
        assert!(content.contains("edit_format = \"diff\""));
        assert!(content.contains("[aide]"));
        assert!(content.contains("theme = \"dark\""));
        assert!(content.contains("[ai_drivers]"));
        assert!(content.contains("enabled = true"));
        assert!(content.contains("[agent]"));
        assert!(content.contains("approval_mode = \"balanced\""));

        // Old ai content must be gone, new content present exactly once.
        assert!(!content.contains("sk-old"));
        assert!(!content.contains("old-model"));
        assert!(!content.contains("[ai.providers.old]"));
        assert!(content.contains("active_provider = \"new-provider\""));
        assert!(content.contains("[ai.providers.new-provider]"));
        assert!(content.contains("api_key = \"sk-new\""));
        assert_eq!(content.matches("[ai]").count(), 1);
        assert_eq!(content.matches("[ai.providers.").count(), 1);
    }

    #[test]
    fn persist_replaces_ai_headers_with_inline_comments_without_duplication() {
        let tmp = tempfile::TempDir::new().unwrap();
        let user_dir = tmp.path().join("home-config");
        let user_path = user_dir.join("config.toml");
        std::fs::create_dir_all(&user_dir).unwrap();

        std::fs::write(
            &user_path,
            r#"[ai] # valid inline comment
active_provider = "old"

[ai.providers.old] # legacy provider
type = "openai_compat"
api_key = "sk-old"

[aider]
model = "claude-3-5-sonnet"

[agent]
approval_mode = "balanced"
"#,
        )
        .unwrap();

        let mut config = CoreConfig::load_from_paths(None, Some(&user_path), None, false);
        config.user_ai.active_provider = Some("new-provider".to_string());
        config.user_ai.providers.clear();
        let provider = ProviderConfig {
            provider_type: Some("openai_compat".to_string()),
            api_key: Some("sk-new".to_string()),
            ..Default::default()
        };
        config
            .user_ai
            .providers
            .insert("new-provider".to_string(), provider);

        persist_config_to_dir(&config, &user_dir).unwrap();

        let content = std::fs::read_to_string(&user_path).unwrap();

        // No duplicate [ai] table; old content fully replaced.
        assert_eq!(content.matches("[ai]").count(), 1);
        assert!(!content.contains("sk-old"));
        assert!(!content.contains("[ai.providers.old]"));
        assert!(content.contains("active_provider = \"new-provider\""));
        assert!(content.contains("[ai.providers.new-provider]"));

        // Non-ai sections survive.
        assert!(content.contains("[aider]"));
        assert!(content.contains("model = \"claude-3-5-sonnet\""));
        assert!(content.contains("[agent]"));

        // Persisted output must be valid TOML that re-parses cleanly.
        let parsed: CoreConfig = toml::from_str(&content).unwrap();
        assert_eq!(parsed.ai.active_provider.as_deref(), Some("new-provider"));
        assert!(parsed.ai.providers.contains_key("new-provider"));
        assert_eq!(parsed.ai.providers.len(), 1);
    }

    #[cfg(unix)]
    #[test]
    fn public_system_policy_disables_host_exec_without_affecting_legacy_loading() {
        use std::os::unix::fs::{MetadataExt, PermissionsExt};

        let temp = tempfile::tempdir().unwrap();
        let system = temp.path().join("system.toml");
        let user = temp.path().join("user.toml");
        std::fs::write(&system, "[headless]\nallow_host_exec = false\n").unwrap();
        std::fs::set_permissions(&system, std::fs::Permissions::from_mode(0o600)).unwrap();
        let owner = std::fs::metadata(&system).unwrap().uid();

        let loaded = CoreConfig::load_public_headless_from_paths(&system, &user, owner).unwrap();
        assert!(!loaded.allow_host_exec);
        assert!(loaded.config.mcp.servers.is_empty());
        assert!(!loaded.config.session.auto_persist);
    }

    #[cfg(unix)]
    #[test]
    fn public_system_policy_rejects_malformed_or_writable_config() {
        use std::os::unix::fs::{MetadataExt, PermissionsExt};

        let temp = tempfile::tempdir().unwrap();
        let system = temp.path().join("system.toml");
        let user = temp.path().join("user.toml");
        std::fs::write(&system, "not valid TOML").unwrap();
        let owner = std::fs::metadata(&system).unwrap().uid();
        assert!(CoreConfig::load_public_headless_from_paths(&system, &user, owner).is_err());

        for headless in ["allow_host_exec = 'invalid'", "future_option = true"] {
            std::fs::write(&system, format!("[headless]\n{headless}\n")).unwrap();
            assert!(CoreConfig::load_public_headless_from_paths(&system, &user, owner).is_err());
        }

        std::fs::write(&system, "[headless]\nallow_host_exec = true\n").unwrap();
        std::fs::set_permissions(&system, std::fs::Permissions::from_mode(0o666)).unwrap();
        assert!(CoreConfig::load_public_headless_from_paths(&system, &user, owner).is_err());
    }

    #[test]
    fn expand_env_vars_terminates_on_self_referential_value() {
        std::env::set_var("COSH_TEST_SELFREF", "${COSH_TEST_SELFREF}");
        let (tx, rx) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let _ = tx.send(expand_env_vars("${COSH_TEST_SELFREF}"));
        });
        let result = rx
            .recv_timeout(std::time::Duration::from_secs(10))
            .expect("expand_env_vars must terminate on a self-referential value");
        assert_eq!(result, "${COSH_TEST_SELFREF}");
        std::env::remove_var("COSH_TEST_SELFREF");
    }

    #[test]
    fn expand_env_vars_expanding_value_does_not_grow() {
        std::env::set_var("COSH_TEST_GROW", "${COSH_TEST_GROW}${COSH_TEST_GROW}");
        let result = expand_env_vars("${COSH_TEST_GROW}");
        assert_eq!(result, "${COSH_TEST_GROW}${COSH_TEST_GROW}");
        std::env::remove_var("COSH_TEST_GROW");
    }

    #[test]
    fn expand_env_vars_unset_variable_expands_to_empty() {
        std::env::remove_var("COSH_TEST_UNSET_3839");
        let result = expand_env_vars("a${COSH_TEST_UNSET_3839}b");
        assert_eq!(result, "ab");
    }

    #[test]
    fn expand_env_vars_multiple_variables() {
        std::env::set_var("COSH_TEST_A", "x");
        std::env::set_var("COSH_TEST_B", "y");
        let result = expand_env_vars("${COSH_TEST_A}-${COSH_TEST_B}");
        assert_eq!(result, "x-y");
        std::env::remove_var("COSH_TEST_A");
        std::env::remove_var("COSH_TEST_B");
    }
}
