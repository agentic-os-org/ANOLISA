use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};

use crate::error::MemoryError;

/// Top-level configuration.
///
/// `deny_unknown_fields` on every struct turns config typos into hard
/// errors at load time. Without it, a misspelt key (`max_read_byes`)
/// silently maps to `default()` and you spend an hour wondering why a
/// limit isn't taking effect.
#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(deny_unknown_fields)]
pub struct AppConfig {
    #[serde(default)]
    pub global: GlobalConfig,
    #[serde(default)]
    pub memory: MemoryConfig,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct GlobalConfig {
    /// User identifier; namespace dir name will be `user-<user_id>`.
    #[serde(default = "default_user_id")]
    pub user_id: String,
}

impl Default for GlobalConfig {
    fn default() -> Self {
        Self {
            user_id: default_user_id(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MemoryConfig {
    /// Intelligence profile that biases tool selection (P4+ honors this).
    #[serde(default = "default_profile")]
    pub profile: Profile,
    #[serde(default)]
    pub paths: PathsConfig,
    #[serde(default)]
    pub session: SessionConfig,
    #[serde(default)]
    pub index: IndexConfig,
    #[serde(default)]
    pub embedding: crate::embedding::EmbeddingConfig,
    #[serde(default)]
    pub mount: MountConfig,
    #[serde(default)]
    pub audit: AuditConfig,
    #[serde(default)]
    pub cgroup: crate::cgroup::CgroupConfig,
    #[serde(default)]
    pub git: crate::git_repo::GitConfig,
    /// Consolidation: auto-extract facts from session audit logs on shutdown.
    #[serde(default)]
    pub consolidation: ConsolidationConfig,
    /// At mount open, reclaim orphaned snapshot artefacts and atomic-write
    /// staging files older than `min_artifact_age_secs`. The age guard
    /// protects recent staging files from other processes.
    #[serde(default)]
    pub snapshot_reclaim: SnapshotReclaimConfig,
    /// Agent memory scope: "shared" (default, all agents see all memories),
    /// "isolated" (each agent only sees its own memories), or
    /// "filter" (each agent sees its own + unscoped memories).
    /// Agent identity comes from MCP_CLIENT_NAME environment variable.
    #[serde(default)]
    pub agent_scope: String,
    /// Maximum bytes returned by a single mem_read call. Files exceeding
    /// this cap are rejected with InvalidArgument to prevent multi-GB
    /// blobs from exhausting memory. Default 1 MiB.
    #[serde(default = "default_max_read_bytes")]
    pub max_read_bytes: u64,
    /// Maximum bytes accepted by a single mem_write call. Caps disk and
    /// JSON-RPC buffer growth from a runaway agent. Default 16 MiB.
    #[serde(default = "default_max_write_bytes")]
    pub max_write_bytes: u64,
    /// Maximum bytes accepted by a single mem_append call. Default 4 MiB
    /// — one append should be a chunk, not a blob; use mem_write for that.
    /// Total file size is still unbounded across many appends, which is
    /// intentional for append-style logging.
    #[serde(default = "default_max_append_bytes")]
    pub max_append_bytes: u64,
    /// Maximum bytes accepted for the `hint` field in memory_observe.
    /// Prevents a rogue/misconfigured model from injecting an arbitrarily
    /// long hint that would bloat the YAML frontmatter block in observed
    /// notes. Hints exceeding this cap are rejected with InvalidArgument.
    /// Default 512 bytes.
    #[serde(default = "default_max_hint_bytes")]
    pub max_hint_bytes: u64,
}

impl Default for MemoryConfig {
    fn default() -> Self {
        Self {
            profile: default_profile(),
            paths: PathsConfig::default(),
            session: SessionConfig::default(),
            index: IndexConfig::default(),
            embedding: crate::embedding::EmbeddingConfig::default(),
            mount: MountConfig::default(),
            audit: AuditConfig::default(),
            cgroup: crate::cgroup::CgroupConfig::default(),
            git: crate::git_repo::GitConfig::default(),
            consolidation: ConsolidationConfig::default(),
            snapshot_reclaim: SnapshotReclaimConfig::default(),
            agent_scope: "shared".to_string(),
            max_read_bytes: default_max_read_bytes(),
            max_write_bytes: default_max_write_bytes(),
            max_append_bytes: default_max_append_bytes(),
            max_hint_bytes: default_max_hint_bytes(),
        }
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AuditConfig {
    /// When true, mirror audit entries to systemd-journald in addition to
    /// `<mount>/.anolisa/audit.log`. Linux-only; silently a no-op on
    /// other platforms or when journald is unreachable.
    #[serde(default)]
    pub journald: bool,
}

/// Configuration for automatic memory consolidation (L1 fact extraction).
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ConsolidationConfig {
    /// Enable auto-consolidation on session end. Default: true.
    #[serde(default = "default_true")]
    pub enabled: bool,
    /// Maximum facts to extract per session. Prevents runaway extraction.
    /// Default: 20.
    #[serde(default = "default_max_facts")]
    pub max_facts: usize,
    /// Minimum tool calls in a session before consolidation triggers.
    /// Short sessions (1-2 calls) aren't worth extracting. Default: 3.
    #[serde(default = "default_min_calls")]
    pub min_tool_calls: usize,
    /// Enable episodic memory extraction. Default: true.
    #[serde(default = "default_true")]
    pub episodic_enabled: bool,
    /// Minimum steps to form an episode. Default: 3.
    #[serde(default = "default_min_episode_steps")]
    pub min_episode_steps: usize,
    /// Max episodes per session. Default: 10.
    #[serde(default = "default_max_episodes")]
    pub max_episodes_per_session: usize,
    /// Enable conflict detection during fact write. Default: true.
    #[serde(default = "default_true")]
    pub conflict_detection: bool,
    /// BM25 score threshold for conflict detection. Default: -2.0.
    #[serde(default = "default_conflict_threshold")]
    pub conflict_bm25_threshold: f64,
    /// Trigger incremental consolidation every N tool calls (0 = disabled).
    /// Default: 0.
    #[serde(default)]
    pub incremental_interval: usize,
}

impl Default for ConsolidationConfig {
    fn default() -> Self {
        Self {
            enabled: default_true(),
            max_facts: default_max_facts(),
            min_tool_calls: default_min_calls(),
            episodic_enabled: default_true(),
            min_episode_steps: default_min_episode_steps(),
            max_episodes_per_session: default_max_episodes(),
            conflict_detection: default_true(),
            conflict_bm25_threshold: default_conflict_threshold(),
            incremental_interval: 0,
        }
    }
}

fn default_conflict_threshold() -> f64 {
    -2.0
}

fn default_min_episode_steps() -> usize {
    3
}

fn default_max_episodes() -> usize {
    10
}

fn default_true() -> bool {
    true
}

fn default_max_facts() -> usize {
    20
}

fn default_min_calls() -> usize {
    3
}

/// Configuration for the snapshot artefact reclaim sweep at mount open.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SnapshotReclaimConfig {
    /// Enable the sweep. Default: true.
    #[serde(default = "default_true")]
    pub enabled: bool,
    /// Minimum artefact age before it is eligible for removal, in seconds.
    /// Default: 86400 (24 h). This gives snapshot and atomic-write staging
    /// files time to be published before another process can reclaim them.
    #[serde(default = "default_reclaim_min_age_secs")]
    pub min_artifact_age_secs: u64,
}

impl Default for SnapshotReclaimConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            min_artifact_age_secs: default_reclaim_min_age_secs(),
        }
    }
}

fn default_reclaim_min_age_secs() -> u64 {
    crate::snapshot::reclaim::DEFAULT_MIN_ARTIFACT_AGE.as_secs()
}

/// Hard floor for `[memory.snapshot_reclaim].min_artifact_age_secs`. The
/// age guard protects in-flight snapshots and atomic writes from another
/// process's sweep. TOML rejects values below one minute at startup
/// (`validate`), and the environment override ignores them with a warning.
/// Single source of truth for both paths and for the docs' "60 s floor".
pub const MIN_ARTIFACT_AGE_FLOOR: u64 = 60;

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MountConfig {
    /// `auto` (Linux→userns, fallback userland; non-Linux→userland),
    /// `userland`, or `userns`. Override via `MEMORY_MOUNT_STRATEGY`.
    #[serde(default)]
    pub strategy: crate::mount::MountStrategyKind,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct IndexConfig {
    /// Enable the BM25 index worker. Disable on `expert` profile or when
    /// you don't want the .anolisa/index/ subdirectory.
    #[serde(default = "default_index_enabled")]
    pub enabled: bool,
    /// Time decay lambda for search ranking. `exp(-lambda * age_days)`.
    /// Default 0.01 (half-life ~69 days). Set to 0.0 to disable.
    #[serde(default = "default_decay_lambda")]
    pub time_decay_lambda: f64,
    /// Time decay alpha: weight of time factor added to search scores.
    /// Default 0.3 — time contributes 30% of the final score boost.
    #[serde(default = "default_decay_alpha")]
    pub time_decay_alpha: f64,
    /// Files with zero access_count older than this many days are marked
    /// as cold (excluded from normal search). Default: 30 days.
    #[serde(default = "default_cold_after_days")]
    pub cold_after_days: u64,
    /// Whether normal search excludes cold files. Default: true.
    #[serde(default = "default_true")]
    pub exclude_cold_on_search: bool,
}

impl Default for IndexConfig {
    fn default() -> Self {
        Self {
            enabled: default_index_enabled(),
            time_decay_lambda: default_decay_lambda(),
            time_decay_alpha: default_decay_alpha(),
            cold_after_days: default_cold_after_days(),
            exclude_cold_on_search: default_true(),
        }
    }
}

fn default_decay_lambda() -> f64 {
    0.01
}

fn default_decay_alpha() -> f64 {
    0.3
}

fn default_cold_after_days() -> u64 {
    30
}

fn default_index_enabled() -> bool {
    true
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SessionConfig {
    /// Base directory for per-process session scratch + log.
    /// Default: `/run/anolisa/sessions` (Linux tmpfs); set
    /// `MEMORY_SESSION_DIR` to override for tests.
    #[serde(default = "default_session_dir")]
    pub base_dir: String,
    /// What to do with the session directory on shutdown.
    #[serde(default)]
    pub end_action: crate::session::EndAction,
}

impl Default for SessionConfig {
    fn default() -> Self {
        Self {
            base_dir: default_session_dir(),
            end_action: crate::session::EndAction::default(),
        }
    }
}

fn default_session_dir() -> String {
    "/run/anolisa/sessions".to_string()
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Profile {
    /// Weak models: structured API preferred (Tier B).
    Basic,
    /// Strong models (default): file tools preferred.
    Advanced,
    /// Frontier models: file tools only — Tier B is hidden.
    Expert,
}

impl Profile {
    /// Whether the given tool is exposed under this profile. The result
    /// gates BOTH `tools/list` (the tool is hidden) AND `tools/call`
    /// (an explicit invocation is rejected with `METHOD_NOT_FOUND`), so
    /// `expert`-profile clients cannot bypass the filter by hard-coding
    /// a Tier B tool name.
    pub fn tool_visible(&self, tool_name: &str) -> bool {
        // Tier B: structured API + sovereignty tools with destructive capability.
        // Hidden on `expert` profile.
        let tier_b = matches!(
            tool_name,
            "memory_search"
                | "memory_observe"
                | "memory_capture"
                | "memory_get_context"
                | "mem_consolidate"
                | "memory_forget"
                | "memory_consent"
        );
        if tier_b && *self == Profile::Expert {
            return false;
        }
        true
    }
}

fn default_profile() -> Profile {
    Profile::Advanced
}

fn default_max_read_bytes() -> u64 {
    1_048_576 // 1 MiB
}

fn default_max_write_bytes() -> u64 {
    16 * 1_048_576 // 16 MiB
}

fn default_max_append_bytes() -> u64 {
    4 * 1_048_576 // 4 MiB
}

fn default_max_hint_bytes() -> u64 {
    512
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PathsConfig {
    /// Base directory under which each namespace lives.
    /// Default: `~/.anolisa/memory`.
    #[serde(default = "default_base_dir")]
    pub base_dir: String,
}

impl Default for PathsConfig {
    fn default() -> Self {
        Self {
            base_dir: default_base_dir(),
        }
    }
}

/// Launchers may export blank values to inherit the file or default.
/// A typo can expose tools, discard session data, or select the wrong mount
/// isolation (the auto probe can trigger SIGSYS under systemd). Reject it
/// even though embedding, boolean, decay and reclaim overrides warn and keep.
/// Errors echo the input. Never use this for secrets such as MEMORY_OPENAI_API_KEY.
fn env_enum<T>(
    name: &str,
    slot: &mut T,
    choices: &str,
    parse: impl FnOnce(&str) -> Option<T>,
) -> Result<()> {
    let Some(raw) = std::env::var_os(name) else {
        return Ok(());
    };
    let invalid = || format!("invalid {name}={raw:?}, expected {choices}");
    let trimmed = raw.to_str().with_context(invalid)?.trim();
    if trimmed.is_empty() {
        return Ok(());
    }
    *slot = parse(trimmed).with_context(invalid)?;
    Ok(())
}

/// Parse an env var as a boolean using the systemd-style truthy /
/// falsy token list. Unknown values fall back to `current` with a
/// `warn!` log — pre-fix any typo silently flipped the flag to `false`.
fn env_bool(name: &str, current: bool) -> bool {
    match std::env::var(name) {
        Ok(v) => match v.trim().to_lowercase().as_str() {
            "1" | "true" | "yes" | "on" => true,
            "0" | "false" | "no" | "off" => false,
            other => {
                tracing::warn!(
                    "env {name}={other:?} not a boolean; keeping current value {current}"
                );
                current
            }
        },
        Err(_) => current,
    }
}

/// Whether `n` may override `[memory.index].time_decay_lambda` from the
/// environment.
///
/// `n >= 0.0` on its own is not the whole rule: `f64::INFINITY` satisfies it,
/// and `AppConfig::load` validates *after* `apply_env_overrides`, so an
/// infinite lambda from the environment used to escape this function's
/// warn-and-ignore contract and hard-fail startup instead — the only override
/// in `apply_env_overrides` that could. `MEMORY_INDEX_TIME_DECAY_ALPHA`
/// already turns `inf` away through its `0.0..=1.0` range check, so rejecting
/// it here also makes the two decay overrides agree on the same input.
///
/// The rule is `AppConfig::validate`'s lambda rule, kept in step with it: a
/// value the override accepts must be a value `validate` accepts.
fn lambda_override_is_usable(n: f64) -> bool {
    n.is_finite() && n >= 0.0
}

/// Read an env var that ought to be a valid `user_id`, validate it, and
/// return `Some` only on success. Invalid values are dropped with a
/// `warn!` log so the caller can fall back to the next source instead of
/// silently using an unsafe value (`USER_ID="../escape"` would otherwise
/// land outside the base dir).
fn read_validated_user_id_env(name: &str) -> Option<String> {
    match std::env::var(name) {
        Ok(v) if v.is_empty() => None,
        Ok(v) => match crate::ns::validate_user_id(&v) {
            Ok(()) => Some(v),
            Err(e) => {
                tracing::warn!("env {name}={v:?} rejected ({e}); ignoring");
                None
            }
        },
        Err(_) => None,
    }
}

fn default_user_id() -> String {
    if let Some(v) = read_validated_user_id_env("USER_ID") {
        return v;
    }
    if let Some(v) = read_validated_user_id_env("USER") {
        return v;
    }
    // Fall back to the OS uid syscall — unforgeable and always succeeds.
    nix::unistd::Uid::current().as_raw().to_string()
}

fn default_base_dir() -> String {
    "~/.anolisa/memory".to_string()
}

impl AppConfig {
    pub fn load(config_path: Option<&Path>) -> Result<Self> {
        // Only the default `~/.anolisa/memory.toml` is optional. A path the
        // operator names with `--config` is one they expect to be read, so a
        // missing file (a typo, a wrong mount) must fail instead of silently
        // starting on built-in defaults: that would drop every setting in it
        // (user_id, base_dir, profile, embedding) without a log line, and
        // memories would land in, or be searched from, the default store.
        let (path, required) = match config_path {
            Some(p) => (p.to_path_buf(), true),
            None => (Self::default_config_path(), false),
        };

        let mut config = if required || path.exists() {
            let content = std::fs::read_to_string(&path)
                .with_context(|| format!("Failed to read config file {}", path.display()))?;
            toml::from_str(&content).context("Failed to parse config TOML")?
        } else {
            Self::default()
        };

        config.apply_env_overrides()?;
        config.validate()?;
        Ok(config)
    }

    /// Reject values that parse fine but would silently corrupt behavior.
    ///
    /// `apply_env_overrides` range-checks the `MEMORY_INDEX_TIME_DECAY_*`
    /// overrides and keeps the current value on a violation, but the config
    /// file — the path operators are told to use — accepted anything TOML
    /// can express, as does a config built in code. Both fields feed
    /// `exp(-lambda * age_days)` straight into every search score, so a sign
    /// typo makes the decay factor *grow* with age and stale memories
    /// outrank fresh ones, while `nan` (TOML floats accept it) degenerates
    /// the ordering entirely. Neither leaves a trace in the index or the
    /// audit log, so both are load-time errors, matching the
    /// `deny_unknown_fields` policy on the structs above.
    pub fn validate(&self) -> crate::error::Result<()> {
        let lambda = self.memory.index.time_decay_lambda;
        if !lambda.is_finite() || lambda < 0.0 {
            return Err(MemoryError::InvalidArgument(format!(
                "[memory.index].time_decay_lambda = {lambda} must be a finite number >= 0; \
                 a negative lambda makes the recency factor grow with age, so stale memories \
                 outrank fresh ones, and a non-finite one degenerates every search score"
            )));
        }
        let alpha = self.memory.index.time_decay_alpha;
        if !alpha.is_finite() || !(0.0..=1.0).contains(&alpha) {
            return Err(MemoryError::InvalidArgument(format!(
                "[memory.index].time_decay_alpha = {alpha} must be a finite number in 0.0..=1.0; \
                 a larger weight lets the recency boost swamp BM25 relevance"
            )));
        }
        // The age guard is the only protection an in-flight create_tarball in
        // another process has — there is no lock or pid file on the snapshot
        // write — so a value below one minute must never reach the sweeper.
        let age = self.memory.snapshot_reclaim.min_artifact_age_secs;
        if age < MIN_ARTIFACT_AGE_FLOOR {
            return Err(MemoryError::InvalidArgument(format!(
                "[memory.snapshot_reclaim].min_artifact_age_secs = {age} must be >= \
                 {MIN_ARTIFACT_AGE_FLOOR}; the age guard is the only protection an in-flight \
                 snapshot in another process has, and a shorter window lets the sweep delete \
                 live snapshot state"
            )));
        }
        let agent_scope = self.memory.agent_scope.as_str();
        if !matches!(agent_scope, "" | "shared" | "isolated" | "filter") {
            return Err(MemoryError::InvalidArgument(format!(
                "[memory].agent_scope = {agent_scope:?} is not a recognised value; \
                 expected \"shared\", \"isolated\", or \"filter\""
            )));
        }
        Ok(())
    }

    fn default_config_path() -> PathBuf {
        let base = dirs::home_dir().unwrap_or_else(|| PathBuf::from("."));
        base.join(".anolisa").join("memory.toml")
    }

    fn apply_env_overrides(&mut self) -> Result<()> {
        if let Some(user_id) = read_validated_user_id_env("USER_ID") {
            self.global.user_id = user_id;
        }
        if let Ok(base) = std::env::var("MEMORY_BASE_DIR") {
            self.memory.paths.base_dir = base;
        }
        env_enum(
            "MEMORY_PROFILE",
            &mut self.memory.profile,
            "basic | advanced | expert",
            |s| match s.to_lowercase().as_str() {
                "basic" => Some(Profile::Basic),
                "advanced" => Some(Profile::Advanced),
                "expert" => Some(Profile::Expert),
                _ => None,
            },
        )?;
        if let Ok(s) = std::env::var("MEMORY_SESSION_DIR") {
            self.memory.session.base_dir = s;
        }
        env_enum(
            "MEMORY_SESSION_END",
            &mut self.memory.session.end_action,
            "discard | keep",
            |s| match s.to_lowercase().as_str() {
                "discard" => Some(crate::session::EndAction::Discard),
                "keep" => Some(crate::session::EndAction::Keep),
                _ => None,
            },
        )?;
        self.memory.index.enabled = env_bool("MEMORY_INDEX_ENABLED", self.memory.index.enabled);
        if let Ok(v) = std::env::var("MEMORY_INDEX_TIME_DECAY_LAMBDA") {
            match v.parse::<f64>() {
                Ok(n) if lambda_override_is_usable(n) => self.memory.index.time_decay_lambda = n,
                Ok(_) => tracing::warn!(
                    "MEMORY_INDEX_TIME_DECAY_LAMBDA must be a finite value >= 0; ignoring"
                ),
                Err(e) => {
                    tracing::warn!("MEMORY_INDEX_TIME_DECAY_LAMBDA={v:?} not a f64: {e}; ignoring")
                }
            }
        }
        if let Ok(v) = std::env::var("MEMORY_INDEX_TIME_DECAY_ALPHA") {
            match v.parse::<f64>() {
                Ok(n) if (0.0..=1.0).contains(&n) => self.memory.index.time_decay_alpha = n,
                Ok(_) => tracing::warn!("MEMORY_INDEX_TIME_DECAY_ALPHA must be 0.0-1.0; ignoring"),
                Err(e) => {
                    tracing::warn!("MEMORY_INDEX_TIME_DECAY_ALPHA={v:?} not a f64: {e}; ignoring")
                }
            }
        }
        if let Ok(v) = std::env::var("MEMORY_INDEX_COLD_AFTER_DAYS") {
            match v.parse::<u64>() {
                Ok(n) => self.memory.index.cold_after_days = n,
                Err(e) => {
                    tracing::warn!("MEMORY_INDEX_COLD_AFTER_DAYS={v:?} not a u64: {e}; ignoring")
                }
            }
        }
        self.memory.index.exclude_cold_on_search = env_bool(
            "MEMORY_INDEX_EXCLUDE_COLD",
            self.memory.index.exclude_cold_on_search,
        );
        env_enum(
            "MEMORY_MOUNT_STRATEGY",
            &mut self.memory.mount.strategy,
            "auto | userland | userns (aliases: default, home, user-ns, namespace)",
            crate::mount::MountStrategyKind::from_str_loose,
        )?;
        self.memory.audit.journald = env_bool("MEMORY_AUDIT_JOURNALD", self.memory.audit.journald);
        // Embedding backend env overrides
        if let Ok(backend) = std::env::var("MEMORY_EMBEDDING_BACKEND") {
            match backend.to_lowercase().as_str() {
                "none" => self.memory.embedding = crate::embedding::EmbeddingConfig::None,
                "openai" => {
                    let api_key = std::env::var("MEMORY_OPENAI_API_KEY")
                        .or_else(|_| std::env::var("OPENAI_API_KEY"))
                        .unwrap_or_default();
                    let model = std::env::var("MEMORY_OPENAI_MODEL")
                        .unwrap_or_else(|_| "text-embedding-3-small".to_string());
                    let base_url = std::env::var("MEMORY_OPENAI_BASE_URL").ok();
                    self.memory.embedding = crate::embedding::EmbeddingConfig::OpenAI {
                        api_key,
                        model,
                        base_url,
                    };
                }
                "ollama" => {
                    let model = std::env::var("MEMORY_OLLAMA_MODEL")
                        .unwrap_or_else(|_| "nomic-embed-text".to_string());
                    let base_url = std::env::var("MEMORY_OLLAMA_BASE_URL")
                        .unwrap_or_else(|_| "http://localhost:11434".to_string());
                    self.memory.embedding =
                        crate::embedding::EmbeddingConfig::Ollama { model, base_url };
                }
                _ => {
                    tracing::warn!("unknown MEMORY_EMBEDDING_BACKEND={backend:?}; keeping config");
                }
            }
        } else {
            // A provider selected in TOML still accepts its field overrides.
            // Only explicit backend selection above resets unspecified fields.
            match &mut self.memory.embedding {
                crate::embedding::EmbeddingConfig::OpenAI {
                    api_key,
                    model,
                    base_url,
                } => {
                    if let Ok(value) = std::env::var("MEMORY_OPENAI_API_KEY") {
                        *api_key = value;
                    }
                    if let Ok(value) = std::env::var("MEMORY_OPENAI_MODEL") {
                        *model = value;
                    }
                    if let Ok(value) = std::env::var("MEMORY_OPENAI_BASE_URL") {
                        *base_url = Some(value);
                    }
                }
                crate::embedding::EmbeddingConfig::Ollama { model, base_url } => {
                    if let Ok(value) = std::env::var("MEMORY_OLLAMA_MODEL") {
                        *model = value;
                    }
                    if let Ok(value) = std::env::var("MEMORY_OLLAMA_BASE_URL") {
                        *base_url = value;
                    }
                }
                crate::embedding::EmbeddingConfig::None => {}
            }
        }
        self.memory.cgroup.enabled = env_bool("MEMORY_CGROUP_ENABLED", self.memory.cgroup.enabled);
        if let Ok(v) = std::env::var("MEMORY_CGROUP_MEMORY_MAX") {
            self.memory.cgroup.memory_max = v;
        }
        self.memory.git.enabled = env_bool("MEMORY_GIT_ENABLED", self.memory.git.enabled);
        self.memory.git.auto_commit =
            env_bool("MEMORY_GIT_AUTO_COMMIT", self.memory.git.auto_commit);
        // Consolidation env overrides
        self.memory.consolidation.enabled = env_bool(
            "MEMORY_CONSOLIDATION_ENABLED",
            self.memory.consolidation.enabled,
        );
        if let Ok(v) = std::env::var("MEMORY_CONSOLIDATION_MAX_FACTS") {
            match v.parse::<usize>() {
                Ok(n) => self.memory.consolidation.max_facts = n,
                Err(e) => tracing::warn!(
                    "MEMORY_CONSOLIDATION_MAX_FACTS={v:?} not a usize: {e}; ignoring"
                ),
            }
        }
        if let Ok(v) = std::env::var("MEMORY_CONSOLIDATION_MIN_CALLS") {
            match v.parse::<usize>() {
                Ok(n) => self.memory.consolidation.min_tool_calls = n,
                Err(e) => tracing::warn!(
                    "MEMORY_CONSOLIDATION_MIN_CALLS={v:?} not a usize: {e}; ignoring"
                ),
            }
        }
        self.memory.consolidation.episodic_enabled = env_bool(
            "MEMORY_EPISODIC_ENABLED",
            self.memory.consolidation.episodic_enabled,
        );
        if let Ok(v) = std::env::var("MEMORY_MIN_EPISODE_STEPS") {
            match v.parse::<usize>() {
                Ok(n) => self.memory.consolidation.min_episode_steps = n,
                Err(e) => {
                    tracing::warn!("MEMORY_MIN_EPISODE_STEPS={v:?} not a usize: {e}; ignoring")
                }
            }
        }
        if let Ok(v) = std::env::var("MEMORY_MAX_EPISODES") {
            match v.parse::<usize>() {
                Ok(n) => self.memory.consolidation.max_episodes_per_session = n,
                Err(e) => tracing::warn!("MEMORY_MAX_EPISODES={v:?} not a usize: {e}; ignoring"),
            }
        }
        self.memory.consolidation.conflict_detection = env_bool(
            "MEMORY_CONFLICT_DETECTION",
            self.memory.consolidation.conflict_detection,
        );
        if let Ok(v) = std::env::var("MEMORY_CONFLICT_THRESHOLD") {
            match v.parse::<f64>() {
                Ok(n) => self.memory.consolidation.conflict_bm25_threshold = n,
                Err(e) => {
                    tracing::warn!("MEMORY_CONFLICT_THRESHOLD={v:?} not a f64: {e}; ignoring")
                }
            }
        }
        self.memory.snapshot_reclaim.enabled = env_bool(
            "MEMORY_SNAPSHOT_RECLAIM_ENABLED",
            self.memory.snapshot_reclaim.enabled,
        );
        if let Ok(v) = std::env::var("MEMORY_SNAPSHOT_RECLAIM_MIN_AGE") {
            match v.parse::<u64>() {
                // Values below the floor are ignored here rather than left
                // for validate() to reject the whole config: an env var is
                // usually a per-invocation tweak, and the age guard is the
                // only protection an in-flight snapshot in another process
                // has, so there is no safe interpretation of a tiny value.
                Ok(n) if n >= MIN_ARTIFACT_AGE_FLOOR => {
                    self.memory.snapshot_reclaim.min_artifact_age_secs = n
                }
                Ok(n) => tracing::warn!(
                    "MEMORY_SNAPSHOT_RECLAIM_MIN_AGE={n} below the {MIN_ARTIFACT_AGE_FLOOR} s \
                     floor would let the sweep delete an in-flight snapshot; ignoring"
                ),
                Err(e) => {
                    tracing::warn!("MEMORY_SNAPSHOT_RECLAIM_MIN_AGE={v:?} not a u64: {e}; ignoring")
                }
            }
        }
        if let Ok(v) = std::env::var("MEMORY_MAX_READ_BYTES") {
            match v.parse::<u64>() {
                Ok(n) => self.memory.max_read_bytes = n,
                Err(e) => tracing::warn!("MEMORY_MAX_READ_BYTES={v:?} not a u64: {e}; ignoring"),
            }
        }
        if let Ok(v) = std::env::var("MEMORY_MAX_WRITE_BYTES") {
            match v.parse::<u64>() {
                Ok(n) => self.memory.max_write_bytes = n,
                Err(e) => tracing::warn!("MEMORY_MAX_WRITE_BYTES={v:?} not a u64: {e}; ignoring"),
            }
        }
        if let Ok(v) = std::env::var("MEMORY_MAX_APPEND_BYTES") {
            match v.parse::<u64>() {
                Ok(n) => self.memory.max_append_bytes = n,
                Err(e) => tracing::warn!("MEMORY_MAX_APPEND_BYTES={v:?} not a u64: {e}; ignoring"),
            }
        }
        if let Ok(v) = std::env::var("MEMORY_MAX_HINT_BYTES") {
            match v.parse::<u64>() {
                Ok(n) => self.memory.max_hint_bytes = n,
                Err(e) => tracing::warn!("MEMORY_MAX_HINT_BYTES={v:?} not a u64: {e}; ignoring"),
            }
        }
        Ok(())
    }

    /// Resolve `~` and return the absolute base dir.
    pub fn resolved_base_dir(&self) -> PathBuf {
        let expanded = shellexpand::tilde(&self.memory.paths.base_dir);
        PathBuf::from(expanded.as_ref())
    }

    /// Resolve `~` in the session base dir.
    pub fn resolved_session_dir(&self) -> PathBuf {
        let expanded = shellexpand::tilde(&self.memory.session.base_dir);
        PathBuf::from(expanded.as_ref())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::embedding::EmbeddingConfig;

    #[test]
    fn embedding_config_default_is_none() {
        let cfg = AppConfig::default();
        assert!(matches!(cfg.memory.embedding, EmbeddingConfig::None));
    }

    #[test]
    fn embedding_config_parses_openai_from_toml() {
        let toml = r#"
            [memory.embedding]
            backend = "openai"
            api_key = "sk-test"
            model = "text-embedding-3-large"
            "#;
        let cfg: AppConfig = toml::from_str(toml).unwrap();
        match &cfg.memory.embedding {
            EmbeddingConfig::OpenAI {
                api_key,
                model,
                base_url,
            } => {
                assert_eq!(api_key, "sk-test");
                assert_eq!(model, "text-embedding-3-large");
                assert!(base_url.is_none());
            }
            other => panic!("expected OpenAI, got {other:?}"),
        }
    }

    #[test]
    fn embedding_config_parses_ollama_from_toml() {
        let toml = r#"
            [memory.embedding]
            backend = "ollama"
            model = "bge-m3"
            base_url = "http://gpu-box:11434"
            "#;
        let cfg: AppConfig = toml::from_str(toml).unwrap();
        match &cfg.memory.embedding {
            EmbeddingConfig::Ollama { model, base_url } => {
                assert_eq!(model, "bge-m3");
                assert_eq!(base_url, "http://gpu-box:11434");
            }
            other => panic!("expected Ollama, got {other:?}"),
        }
    }

    #[test]
    fn embedding_config_parses_none_from_toml() {
        let toml = r#"
            [memory.embedding]
            backend = "none"
            "#;
        let cfg: AppConfig = toml::from_str(toml).unwrap();
        assert!(matches!(cfg.memory.embedding, EmbeddingConfig::None));
    }

    #[test]
    fn embedding_config_env_override_defaults_to_none() {
        // When MEMORY_EMBEDDING_BACKEND is not set, config stays at default (None).
        let mut cfg = AppConfig::default();
        cfg.apply_env_overrides().unwrap();
        assert!(matches!(cfg.memory.embedding, EmbeddingConfig::None));
    }

    #[test]
    fn shipped_default_toml_parses() {
        let toml_src = include_str!("../config/default.toml");
        let cfg: AppConfig = toml::from_str(toml_src).expect("shipped default.toml must parse");
        assert!(cfg.memory.consolidation.enabled);
        assert!(cfg.memory.consolidation.max_facts > 0);
        cfg.validate()
            .expect("shipped default.toml must stay inside the validated ranges");
    }

    /// Load `toml_src` through the real file path. `toml::from_str` alone
    /// skips `validate`, which is exactly the hole these tests pin shut.
    fn load_toml_file(toml_src: &str) -> anyhow::Result<AppConfig> {
        let file = tempfile::NamedTempFile::new().expect("a temp dir must be writable");
        std::fs::write(file.path(), toml_src).expect("the temp config must be writable");
        AppConfig::load(Some(file.path()))
    }

    static ENV_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());
    const ENUM_CHILD: &str = "ANOLISA_ENUM_TEST_CHILD";
    const ENUM_OK: &str = "ENUM_ENV_CHILD_SENTINEL_OK";
    const ENUM_TOML: &str = "[memory]\nprofile='basic'\n[memory.session]\nend_action='keep'\n\
                             [memory.mount]\nstrategy='userland'\n";

    // Scope the overrides to one child. Even a panicking case leaves the
    // parent environment untouched and releases its lock on unwind.
    fn check_enum_case(test: &str, case: &str, vars: &[(&str, &std::ffi::OsStr)]) {
        // Keep load(None) independent of the developer's ~/.anolisa/memory.toml.
        let home = tempfile::tempdir().unwrap();
        let out = std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", test, "--nocapture"])
            .env_clear()
            .env("HOME", home.path())
            .env(ENUM_CHILD, case)
            .envs(vars.iter().copied())
            .output()
            .unwrap();
        let stdout = String::from_utf8_lossy(&out.stdout);
        assert!(
            out.status.success() && stdout.contains(ENUM_OK),
            "{case} {vars:?}: {stdout}\n{}",
            String::from_utf8_lossy(&out.stderr)
        );
    }

    #[test]
    fn load_trims_enum_overrides() {
        let _guard = ENV_LOCK
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if let Ok(expected) = std::env::var(ENUM_CHILD) {
            for cfg in [load_toml_file(ENUM_TOML), AppConfig::load(None)] {
                let m = cfg.unwrap().memory;
                assert_eq!(m.profile, Profile::Expert);
                assert_eq!(m.session.end_action, crate::session::EndAction::Discard);
                assert_eq!(m.mount.strategy.as_str(), expected);
            }
            println!("{ENUM_OK}");
            return;
        }
        for (value, expected) in [
            (" UsErNs\t", "userns"),
            ("\tDeFaUlT ", "auto"),
            (" HoMe\n", "userland"),
            (" UsEr-Ns ", "userns"),
            ("\nNaMeSpAcE\t", "userns"),
        ] {
            check_enum_case(
                "config::tests::load_trims_enum_overrides",
                expected,
                &[
                    ("MEMORY_PROFILE", "  ExPeRt\t".as_ref()),
                    ("MEMORY_SESSION_END", "\tDisCaRd \n".as_ref()),
                    ("MEMORY_MOUNT_STRATEGY", value.as_ref()),
                ],
            );
        }
    }

    #[test]
    fn load_checks_enum_overrides() {
        use crate::mount::MountStrategyKind;
        use crate::session::EndAction;

        let _guard = ENV_LOCK
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        const TEST: &str = "config::tests::load_checks_enum_overrides";
        let cases = [
            ("MEMORY_PROFILE", "expet", "basic advanced expert"),
            ("MEMORY_SESSION_END", "keepp", "discard keep"),
            ("MEMORY_MOUNT_STRATEGY", "bogus", "auto userland userns"),
        ];
        if let Ok(name) = std::env::var(ENUM_CHILD) {
            if name == "inherit" {
                let file = load_toml_file(ENUM_TOML).unwrap().memory;
                assert_eq!(file.profile, Profile::Basic);
                assert_eq!(file.session.end_action, EndAction::Keep);
                assert_eq!(file.mount.strategy, MountStrategyKind::Userland);
                let defaults = AppConfig::load(None).unwrap().memory;
                assert_eq!(defaults.profile, Profile::Advanced);
                assert_eq!(defaults.session.end_action, EndAction::Discard);
                assert_eq!(defaults.mount.strategy, MountStrategyKind::Auto);
                println!("{ENUM_OK}");
                return;
            }
            let (_, _, choices) = cases.iter().find(|c| c.0 == name).unwrap();
            let value = std::env::var_os(&name).unwrap();
            for result in [load_toml_file(ENUM_TOML), AppConfig::load(None)] {
                let Err(err) = result else {
                    panic!("accepted {name}={value:?}");
                };
                let msg = err.to_string();
                assert!(
                    msg.contains(&name) && msg.contains(&format!("{value:?}")),
                    "{msg}"
                );
                assert!(choices.split_whitespace().all(|v| msg.contains(v)), "{msg}");
            }
            println!("{ENUM_OK}");
            return;
        }

        check_enum_case(TEST, "inherit", &[]);
        for blank in ["", " ", "   ", "\t\n"] {
            check_enum_case(
                TEST,
                "inherit",
                &cases.map(|(name, _, _)| (name, blank.as_ref())),
            );
        }
        check_enum_case(
            TEST,
            "MEMORY_MOUNT_STRATEGY",
            &[("MEMORY_MOUNT_STRATEGY", "us erns".as_ref())],
        );
        for (name, typo, _) in cases {
            check_enum_case(TEST, name, &[(name, typo.as_ref())]);
            let padded = format!(" {typo} ");
            check_enum_case(TEST, name, &[(name, padded.as_ref())]);
            #[cfg(unix)]
            {
                use std::os::unix::ffi::OsStringExt;
                let bad = std::ffi::OsString::from_vec(vec![0xff]);
                check_enum_case(TEST, name, &[(name, &bad)]);
            }
        }
    }

    #[test]
    fn load_rejects_missing_explicit_config_file() {
        // `--config` with a mistyped path used to load the built-in defaults
        // and exit 0, silently ignoring every setting the operator meant to
        // apply. Only the default path is optional.
        let dir = tempfile::tempdir().expect("a temp dir must be writable");
        let missing = dir.path().join("no-such-memory.toml");
        let err = AppConfig::load(Some(&missing))
            .expect_err("an explicit config path that does not exist must not load");
        let msg = format!("{err:#}");
        assert!(msg.contains("Failed to read config file"), "{msg}");
        assert!(msg.contains("no-such-memory.toml"), "{msg}");
    }

    #[test]
    fn load_rejects_negative_decay_lambda_from_file() {
        // A sign typo in memory.toml used to load cleanly and then invert
        // recency ranking for every query — see
        // `negative_lambda_inverts_recency_ranking` in the BM25 store for
        // the ranking damage this guard prevents.
        let err = load_toml_file("[memory.index]\ntime_decay_lambda = -0.01\n")
            .expect_err("a negative lambda must not load");
        let msg = err.to_string();
        assert!(msg.contains("[memory.index].time_decay_lambda"), "{msg}");
        assert!(msg.contains("-0.01"), "{msg}");
    }

    #[test]
    fn load_rejects_alpha_above_one_from_file() {
        let err = load_toml_file("[memory.index]\ntime_decay_alpha = 5.0\n")
            .expect_err("alpha above 1.0 must not load");
        let msg = err.to_string();
        assert!(msg.contains("[memory.index].time_decay_alpha"), "{msg}");
        assert!(msg.contains('5'), "{msg}");
        assert!(msg.contains("0.0..=1.0"), "{msg}");
    }

    #[test]
    fn load_rejects_nan_lambda() {
        // TOML floats accept `nan`, and NaN poisons every adjusted score,
        // degenerating the `total_cmp` ordering the search paths rely on.
        let err = load_toml_file("[memory.index]\ntime_decay_lambda = nan\n")
            .expect_err("nan must not load");
        let msg = err.to_string();
        assert!(msg.contains("[memory.index].time_decay_lambda"), "{msg}");
        assert!(msg.contains("NaN"), "{msg}");
    }

    #[test]
    fn load_rejects_infinite_decay_values() {
        // `inf` also parses as an f64 and reaches the scorer, where it turns
        // the recency boost into inf-or-NaN.
        for key in ["time_decay_lambda", "time_decay_alpha"] {
            let err = load_toml_file(&format!("[memory.index]\n{key} = inf\n"))
                .err()
                .unwrap_or_else(|| panic!("{key} = inf must not load"));
            assert!(err.to_string().contains(key), "{err}");
        }
    }

    #[test]
    fn load_accepts_documented_ranges() {
        // 0.0 disables decay and 1.0 is the documented ceiling for alpha;
        // both are legitimate operator settings and must keep loading.
        let cfg =
            load_toml_file("[memory.index]\ntime_decay_lambda = 0.0\ntime_decay_alpha = 1.0\n")
                .expect("the documented extremes must load");
        assert_eq!(cfg.memory.index.time_decay_lambda, 0.0);
        assert_eq!(cfg.memory.index.time_decay_alpha, 1.0);

        AppConfig::default()
            .validate()
            .expect("the built-in defaults must validate");
    }

    #[test]
    fn validate_rejects_programmatic_config() {
        // `MemoryService::new` is reachable without `AppConfig::load`
        // (embedders, tests), so the guard has to sit on the config itself
        // rather than in the loader.
        let mut cfg = AppConfig::default();
        cfg.memory.index.time_decay_alpha = 1.5;
        let err = cfg
            .validate()
            .expect_err("alpha above 1.0 must be rejected");
        assert!(
            matches!(err, MemoryError::InvalidArgument(_)),
            "expected InvalidArgument, got {err:?}"
        );
        assert!(err.to_string().contains("1.5"), "{err}");

        cfg = AppConfig::default();
        cfg.memory.index.time_decay_lambda = f64::NAN;
        assert!(cfg.validate().is_err(), "NaN lambda must be rejected");
    }

    #[test]
    fn lambda_override_refuses_what_validate_refuses() {
        // `load` applies the env overrides and only then validates, so the
        // override has to turn away every value `validate` would: anything it
        // lets through becomes a startup failure instead of the
        // warn-and-keep-the-file-value contract the rest of
        // `apply_env_overrides` follows. `inf` is the value that used to slip
        // past a bare `n >= 0.0`.
        for rejected in [f64::INFINITY, f64::NEG_INFINITY, f64::NAN, -0.01] {
            assert!(
                !lambda_override_is_usable(rejected),
                "{rejected} must be ignored, not applied"
            );
        }
        // 0.0 is the documented "decay disabled" setting, so the floor stays
        // inclusive; a large finite lambda is an aggressive half-life, not a
        // range violation.
        for accepted in [0.0, 0.01, 1.0e6] {
            assert!(
                lambda_override_is_usable(accepted),
                "{accepted} is a usable decay rate and must apply"
            );
        }
    }

    #[test]
    fn lambda_override_and_validate_agree() {
        // The two guards are one rule seen from two sides: whatever the env
        // override is willing to write into the config must survive the
        // `validate` that `load` runs immediately afterwards.
        let mut cfg = AppConfig::default();
        for candidate in [
            f64::INFINITY,
            f64::NEG_INFINITY,
            f64::NAN,
            -0.01,
            0.0,
            0.01,
            1.0e6,
        ] {
            cfg.memory.index.time_decay_lambda = candidate;
            let validated = cfg.validate().is_ok();
            assert!(
                !lambda_override_is_usable(candidate) || validated,
                "the override accepts {candidate} but validate() rejects it, \
                 so MEMORY_INDEX_TIME_DECAY_LAMBDA={candidate} would fail startup"
            );
        }
    }

    #[test]
    fn reclaim_age_floor_and_validate_agree() {
        // The two guards are one rule seen from two sides: the env override
        // accepts exactly what `validate` accepts, and both read the same
        // MIN_ARTIFACT_AGE_FLOOR constant. The override is exercised for
        // real (apply_env_overrides runs the actual gate), so a guard that
        // drifts to its own literal fails here.
        let _guard = ENV_LOCK
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        for candidate in [
            0,
            MIN_ARTIFACT_AGE_FLOOR - 1,
            MIN_ARTIFACT_AGE_FLOOR,
            MIN_ARTIFACT_AGE_FLOOR + 1,
            86_400,
        ] {
            // SAFETY: single-threaded access to this env var is guaranteed
            // by ENV_LOCK; no other thread reads it during the test.
            unsafe { std::env::set_var("MEMORY_SNAPSHOT_RECLAIM_MIN_AGE", candidate.to_string()) };
            let mut env_cfg = AppConfig::default();
            env_cfg.apply_env_overrides().unwrap();
            unsafe { std::env::remove_var("MEMORY_SNAPSHOT_RECLAIM_MIN_AGE") };
            let accepted = env_cfg.memory.snapshot_reclaim.min_artifact_age_secs == candidate;

            let mut toml_cfg = AppConfig::default();
            toml_cfg.memory.snapshot_reclaim.min_artifact_age_secs = candidate;
            let validated = toml_cfg.validate().is_ok();

            assert!(
                accepted == (candidate >= MIN_ARTIFACT_AGE_FLOOR),
                "the env override's decision for {candidate} disagrees with the floor: \
                 accepted={accepted}, expected={}",
                candidate >= MIN_ARTIFACT_AGE_FLOOR
            );
            assert!(
                accepted == validated,
                "the env override accepts {candidate} but validate() rejects it (or vice versa), \
                 so MEMORY_SNAPSHOT_RECLAIM_MIN_AGE={candidate} and TOML-configured \
                 {candidate} disagree"
            );
        }
    }

    #[test]
    fn validate_rejects_unrecognised_configured_agent_scope() {
        for valid in ["", "shared", "isolated", "filter"] {
            let mut cfg = AppConfig::default();
            cfg.memory.agent_scope = valid.to_string();
            assert!(
                cfg.validate().is_ok(),
                "expected agent_scope={valid:?} to validate"
            );
        }
        for invalid in ["isolated:alpha", "Isolated", "filter:alpha", "strict", " "] {
            let mut cfg = AppConfig::default();
            cfg.memory.agent_scope = invalid.to_string();
            let err = cfg
                .validate()
                .expect_err(&format!("agent_scope={invalid:?} must be rejected"));
            assert!(
                matches!(err, MemoryError::InvalidArgument(ref msg) if msg.contains("agent_scope")),
                "expected InvalidArgument mentioning agent_scope for {invalid:?}, got {err:?}"
            );
            let toml_err = load_toml_file(&format!("[memory]\nagent_scope = {invalid:?}\n"))
                .expect_err(&format!("TOML load must reject agent_scope={invalid:?}"));
            assert!(
                toml_err.to_string().contains("agent_scope"),
                "TOML load error for agent_scope={invalid:?} must mention agent_scope, got {toml_err:?}"
            );
        }
    }
}
