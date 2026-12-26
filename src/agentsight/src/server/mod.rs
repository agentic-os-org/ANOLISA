//! API server module
//!
//! Provides a lightweight HTTP API server using actix-web for querying
//! AgentSight storage data, and optionally serves the embedded frontend.

pub mod auth;
mod cache;
mod capabilities;
mod causal;
pub(crate) mod causal_store;
mod containment;
mod enforcement;
mod handlers;
pub mod optimize;
mod preferences;
mod resource_anomalies;
mod reuse;
mod secret;
pub(crate) mod storage_status;
mod system_audit;
mod token_savings;
mod tokenless;
mod ws_ckpt;

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, RwLock};
use std::time::{Duration, Instant};

use actix_cors::Cors;
use actix_web::{App, HttpRequest, HttpResponse, HttpServer, Responder, get, web};
use agentsight_audit::{AuditService, AuditStore};
use agentsight_sqlite_lifecycle::{LifecycleError, MaintenanceJob};
use include_dir::{Dir, include_dir};

use crate::config::{
    CAUSAL_DB_NAME, ENFORCEMENT_DB_NAME, INTERRUPTION_DB_NAME, OPTIMIZATION_DB_NAME,
    PeriodicStoragePolicy, REUSE_DB_NAME, SECURITY_AUDIT_DB_NAME, ServerAuthConfig, StorageConfig,
    TRAJECTORY_DB_NAME,
};
use crate::database::{
    DatabaseAccess, DatabaseCoverage, DatabaseId, DatabaseManager, DatabaseManagerError,
    DatabaseSpec,
};
use crate::enforcement::{EnforcementClient, EnforcementCoordinator, EnforcementStore};
use crate::grader::EvaluationStore;
use crate::health::{HealthChecker, HealthStore};
use crate::security::{ContainmentCoordinator, SecurityCoordinator};
use crate::storage::sqlite::{GenAISqliteStore, InterruptionStore};
use agentsight_trajectory_collector::TrajectoryStore;

use self::auth::{AuthMiddleware, DashboardAuth};

/// Embedded frontend static files (built from dashboard/ via `npm run build:embed`)
/// The directory `frontend-dist/` must exist at compile time; if it is absent
/// (e.g. first build before running npm), Rust will use an empty dir.
static FRONTEND: Dir<'static> = include_dir!("$CARGO_MANIFEST_DIR/frontend-dist");

/// agent-sec security observability integration configuration.
#[derive(Clone, Debug)]
pub struct SecurityObservabilityConfig {
    /// Per-request daemon timeout.
    pub timeout_ms: u64,
}

impl Default for SecurityObservabilityConfig {
    fn default() -> Self {
        Self { timeout_ms: 5_000 }
    }
}

/// Shared application state accessible from all handlers
pub struct AppState {
    /// Path to the SQLite database file
    pub storage_path: PathBuf,
    /// Shared GenAI event store opened once when the server starts.
    pub genai_store: Option<Arc<GenAISqliteStore>>,
    /// Server start time (for uptime calculation)
    pub start_time: Instant,
    /// Shared health store populated by the background HealthChecker
    pub health_store: Arc<RwLock<HealthStore>>,
    /// Interruption events store
    pub interruption_store: Option<Arc<InterruptionStore>>,
    /// Grader evaluation store
    pub evaluation_store: Arc<EvaluationStore>,
    /// Desired enforcement state and privileged-service client.
    pub enforcement: Option<Arc<EnforcementCoordinator>>,
    /// Case-level durable containment orchestration.
    pub containment: Option<Arc<ContainmentCoordinator>>,
    /// AgentSight-owned system-audit application service.
    pub audit_service: Arc<AuditService>,
    /// agent-sec security observability integration configuration
    pub security_observability: SecurityObservabilityConfig,
    /// Dashboard authentication state
    pub auth: Arc<DashboardAuth>,
    /// Optimization analysis state (LLM config + result store)
    pub optimize: Option<Arc<optimize::OptimizeState>>,
    /// Trajectory reuse labels (`reuse.db`).
    ///
    /// `None` when the private store could not be opened: labels are a
    /// dashboard feature, so the rest of the server still serves and the
    /// endpoints report why rather than the process refusing to start.
    pub reuse_store: Option<Arc<crate::reuse::ReuseStore>>,
    /// Runtime configuration file backing the storage settings panel.
    pub config_path: Option<PathBuf>,
    /// Global SQLite capacity budget shared with the maintenance worker.
    pub storage_budget: Arc<crate::storage_budget::StorageBudget>,
    /// Read-only store over collected trajectories (`trajectories.db`)
    ///
    /// Wrapped in `RwLock` so `trajectory_store()` can memoize lazy opens
    /// (write once when the DB first appears, read on every subsequent call).
    pub trajectory_store: Arc<RwLock<Option<Arc<TrajectoryStore>>>>,
    /// Whether a model may be asked to label trajectories the rules could not
    /// place. Off by default: every judgement is a paid request.
    pub reuse_llm_judge_enabled: bool,
    /// Durable causal attribution results (`causal.db`).
    ///
    /// `None` when the private store could not be opened: attribution still
    /// runs and still serves from its in-memory cache, it just stops surviving
    /// restarts — a degraded mode beats refusing to serve at all.
    pub causal_store: Option<Arc<causal_store::CausalCaseStore>>,
}

impl AppState {
    /// Return a trajectory store if collection has produced `trajectories.db`.
    ///
    /// `serve` is commonly started before `trace`; in that case the DB does not
    /// exist at server startup. Re-checking on demand lets the UI show newly
    /// collected log sessions without requiring a server restart.
    pub fn trajectory_store(&self) -> Option<Arc<TrajectoryStore>> {
        // Fast path: already opened
        {
            let guard = self
                .trajectory_store
                .read()
                .unwrap_or_else(|e| e.into_inner());
            if let Some(store) = guard.as_ref() {
                return Some(Arc::clone(store));
            }
        }

        // Check if DB exists
        let db_path = storage_data_dir(&self.storage_path).join("trajectories.db");
        if !db_path.exists() {
            return None;
        }

        // Try to open; upgrade to write lock to memoize
        match TrajectoryStore::open_read_only_existing(&db_path) {
            Ok(store) => {
                let mut guard = self
                    .trajectory_store
                    .write()
                    .unwrap_or_else(|e| e.into_inner());
                // Double-check: another thread may have opened it while we waited
                if let Some(existing) = guard.as_ref() {
                    Some(Arc::clone(existing))
                } else {
                    let arc = Arc::new(store);
                    *guard = Some(Arc::clone(&arc));
                    log::info!("Trajectory store opened lazily at {db_path:?}");
                    Some(arc)
                }
            }
            Err(e) => {
                log::warn!("Failed to lazily open trajectory store: {e}");
                None
            }
        }
    }

    /// Return a memoized read-write handle to `trajectories.db`, opening
    /// (creating or migrating if needed) only when no writable handle is
    /// already cached.
    ///
    /// [`Self::trajectory_store`] stays read-only and non-creating for browse
    /// paths so Dashboard traffic never creates or mutates `trajectories.db`.
    /// Callers that persist optimization trajectories (`opt:<session>`) must
    /// use this accessor instead of writing through a read-only handle.
    pub fn writable_trajectory_store(&self) -> Option<Arc<TrajectoryStore>> {
        if let Some(store) = self
            .trajectory_store
            .read()
            .unwrap_or_else(|e| e.into_inner())
            .as_ref()
            .filter(|store| !store.is_read_only())
        {
            return Some(Arc::clone(store));
        }

        let db_path = storage_data_dir(&self.storage_path).join(TRAJECTORY_DB_NAME);
        match TrajectoryStore::new_with_path(&db_path) {
            Ok(store) => {
                let arc = Arc::new(store);
                let mut guard = self
                    .trajectory_store
                    .write()
                    .unwrap_or_else(|e| e.into_inner());
                if let Some(existing) = guard.as_ref().filter(|store| !store.is_read_only()) {
                    return Some(Arc::clone(existing));
                }
                *guard = Some(Arc::clone(&arc));
                Some(arc)
            }
            Err(e) => {
                log::warn!("Failed to open writable trajectory store at {db_path:?}: {e}");
                None
            }
        }
    }
}

// ─── Static file handler ─────────────────────────────────────────────────────

/// Serve embedded frontend files.
/// Any path that doesn't start with /api or /health is treated as a static
/// asset; unknown paths fall back to index.html (SPA client-side routing).
#[get("/")]
async fn serve_frontend_root() -> impl Responder {
    serve_frontend_path("")
}

#[get("/{tail:.*}")]
async fn serve_frontend(req: HttpRequest) -> impl Responder {
    let path = req.match_info().get("tail").unwrap_or("");
    serve_frontend_path(path)
}

fn serve_frontend_path(path: &str) -> HttpResponse {
    // Try exact match first
    let file = if path.is_empty() {
        FRONTEND.get_file("index.html")
    } else {
        FRONTEND.get_file(path)
    };

    match file {
        Some(f) => {
            let mime = if path.is_empty() {
                "text/html; charset=utf-8"
            } else {
                mime_for_path(path)
            };
            HttpResponse::Ok().content_type(mime).body(f.contents())
        }
        None => {
            // SPA fallback: return index.html for unmatched paths
            match FRONTEND.get_file("index.html") {
                Some(index) => HttpResponse::Ok()
                    .content_type("text/html; charset=utf-8")
                    .body(index.contents()),
                None => HttpResponse::NotFound()
                    .body("Frontend not embedded. Run `npm run build:embed` first."),
            }
        }
    }
}

fn mime_for_path(path: &str) -> &'static str {
    if path.ends_with(".html") {
        "text/html; charset=utf-8"
    } else if path.ends_with(".js") {
        "application/javascript; charset=utf-8"
    } else if path.ends_with(".css") {
        "text/css; charset=utf-8"
    } else if path.ends_with(".json") {
        "application/json"
    } else if path.ends_with(".svg") {
        "image/svg+xml"
    } else if path.ends_with(".png") {
        "image/png"
    } else if path.ends_with(".ico") {
        "image/x-icon"
    } else if path.ends_with(".woff2") {
        "font/woff2"
    } else {
        "application/octet-stream"
    }
}

fn configure_routes(cfg: &mut web::ServiceConfig) {
    cfg
        // Top-level health & metrics (not under /api)
        .service(handlers::health)
        .service(handlers::metrics)
        // Auth endpoints (exempt from middleware)
        .service(
            web::scope("/api/auth")
                .service(handlers::auth_status)
                .service(handlers::auth_verify)
                .service(web::resource("/login").route(web::post().to(handlers::auth_login))),
        )
        // All API routes under /api scope
        .service(
            web::scope("/api")
                .service(handlers::list_sessions)
                .service(handlers::list_traces_by_session)
                .service(handlers::get_session_resources)
                .service(handlers::get_trace_detail)
                .service(handlers::get_conversation_events)
                .service(handlers::evaluate_grader)
                .service(handlers::latest_grader)
                .service(handlers::list_agent_names)
                .service(handlers::get_timeseries)
                .service(handlers::get_latency_metrics)
                .service(cache::get_cache_diagnosis)
                .service(resource_anomalies::list)
                .service(resource_anomalies::diagnose)
                .service(resource_anomalies::targets)
                .service(resource_anomalies::trend)
                .service(handlers::export_atif_trace)
                .service(handlers::export_atif_session)
                .service(handlers::export_atif_conversation)
                .service(ws_ckpt::get_snapshots)
                .service(ws_ckpt::snapshot_availability)
                .service(ws_ckpt::diff)
                .service(ws_ckpt::prepare)
                .service(ws_ckpt::execute)
                .service(ws_ckpt::restore_result)
                .service(handlers::get_agent_health)
                .service(handlers::get_agent_process_health)
                .service(
                    web::resource("/agent-health/{pid}")
                        .route(web::delete().to(handlers::delete_agent_health)),
                )
                .service(handlers::restart_agent_health)
                // Interruption API routes
                .service(handlers::list_interruptions)
                .service(handlers::interruption_count)
                .service(handlers::interruption_stats)
                .service(handlers::interruption_session_counts)
                .service(handlers::interruption_conversation_counts)
                .service(handlers::list_session_interruptions)
                .service(handlers::list_conversation_interruptions)
                .service(
                    web::resource("/interruptions/{interruption_id}/resolve")
                        .route(web::post().to(handlers::resolve_interruption)),
                )
                .service(handlers::get_interruption)
                .service(token_savings::get_token_savings)
                .service(tokenless::refresh)
                .service(tokenless::get_records)
                .service(tokenless::get_record)
                .service(token_savings::get_session_savings)
                // AgentSight local security and system-audit API routes
                .service(handlers::security_status)
                .service(handlers::security_summary)
                .service(handlers::security_events_count_by)
                .service(handlers::security_events_list)
                .service(handlers::security_event_detail)
                .service(handlers::security_observability_sessions)
                .service(handlers::security_observability_runs)
                .service(handlers::security_observability_timeline)
                .service(system_audit::summary)
                .service(system_audit::sessions)
                .service(system_audit::events)
                .service(system_audit::cases)
                .service(system_audit::case_detail)
                .service(system_audit::review_case)
                .service(containment::containment_plan)
                .service(containment::contain_case)
                // AgentSight-owned enforcement API routes
                .service(enforcement::health)
                .service(enforcement::apply_binding)
                .service(enforcement::apply_file_binding)
                .service(enforcement::apply_file_read_binding)
                .service(enforcement::apply_credential_binding)
                .service(enforcement::preview_agent_protection)
                .service(enforcement::list_bindings)
                .service(enforcement::detach_binding)
                .service(enforcement::list_violations)
                // Skill Metrics API routes
                .service(handlers::skill_metrics_all)
                .service(handlers::skill_metrics_downloads)
                .service(handlers::skill_metrics_loads)
                .service(handlers::skill_metrics_usage_ratio)
                .service(handlers::skill_metrics_distribution)
                .service(handlers::skill_metrics_hotness)
                // Optimization analysis API routes
                .service(optimize::run_optimization)
                .service(optimize::get_optimization_results)
                .service(optimize::list_optimization_history)
                .service(optimize::get_optimize_config)
                .service(optimize::update_optimize_config)
                .service(optimize::semantic_search_sessions)
                // User preference analysis API routes (export before the shorter path)
                .service(reuse::run_judgements)
                .service(reuse::apply_label)
                .service(reuse::confirm_labels)
                .service(reuse::label_stats)
                .service(reuse::list_sessions)
                .service(reuse::run_triage)
                .service(preferences::export_preferences)
                .service(preferences::get_preferences)
                .service(preferences::get_preference_turns)
                // Causal attribution API routes
                .service(causal::run_causal_attribution)
                // Trajectory collection API routes (static paths before the dynamic segment)
                .service(handlers::list_trajectories)
                .service(handlers::trajectory_filters)
                .service(handlers::list_trajectory_steps)
                .service(handlers::get_trajectory_detail)
                // Storage lifecycle status
                .service(storage_status::get_storage_status)
                .service(storage_status::post_storage_config)
                // API self-documentation
                .service(web::resource("/docs").route(web::get().to(api_docs)))
                .default_service(web::route().to(api_not_found)),
        )
        // Health scope with not-found fallback
        .service(web::scope("/health").default_service(web::route().to(api_not_found)))
        // Frontend static files (catch-all, must be last)
        .service(serve_frontend_root)
        .service(serve_frontend);
}

/// Route inventory served by `GET /api/docs`.
///
/// Keep in sync with `configure_routes` above — the doc test in this module
/// spot-checks a few entries but cannot detect every drift.
const API_ROUTES: &[(&str, &str, &str)] = &[
    (
        "GET",
        "/api/ws-ckpt/{kind}/{id}/snapshots",
        "ATIF steps and workspace snapshots",
    ),
    (
        "HEAD",
        "/api/ws-ckpt/{kind}/{id}/snapshots",
        "Whether a registered workspace is available for the trajectory",
    ),
    (
        "POST",
        "/api/ws-ckpt/diff",
        "File changes against the current workspace",
    ),
    (
        "POST",
        "/api/ws-ckpt/restore/prepare",
        "Verify file changes and prepare rollback confirmation",
    ),
    (
        "POST",
        "/api/ws-ckpt/restore/execute",
        "Confirm an exact guarded restore",
    ),
    (
        "POST",
        "/api/ws-ckpt/restore/result",
        "Query durable restore evidence",
    ),
    ("GET", "/health", "Liveness probe (localhost only)"),
    ("GET", "/metrics", "Prometheus metrics (localhost only)"),
    (
        "GET",
        "/api/auth/status",
        "Whether dashboard auth is enabled",
    ),
    ("GET", "/api/auth/verify", "Verify a dashboard token"),
    (
        "POST",
        "/api/auth/login",
        "Exchange token for a session cookie",
    ),
    ("GET", "/api/docs", "This route list"),
    ("GET", "/api/sessions", "List observed agent sessions"),
    (
        "POST",
        "/api/sessions/search",
        "Semantic session search via the configured LLM",
    ),
    (
        "GET",
        "/api/sessions/{session_id}/traces",
        "Traces of a session",
    ),
    (
        "GET",
        "/api/sessions/{session_id}/resources",
        "Process resource timeline of a session",
    ),
    ("GET", "/api/traces/{trace_id}", "Trace detail"),
    (
        "GET",
        "/api/conversations/{conversation_id}",
        "Conversation events",
    ),
    ("GET", "/api/agent-names", "Distinct agent names"),
    ("GET", "/api/timeseries", "Token/call time series"),
    ("GET", "/api/metrics/latency", "LLM latency metrics"),
    (
        "GET",
        "/api/metrics/resource-anomalies",
        "Process resource alerts, recoveries and per-file write diagnostics",
    ),
    (
        "GET",
        "/api/metrics/resource-targets",
        "Recently sampled process generations",
    ),
    (
        "POST",
        "/api/metrics/file-diagnosis",
        "Request a 15-second write diagnosis for a sampled PID and process_start_ticks",
    ),
    (
        "GET",
        "/api/metrics/resource-trend",
        "Process write rate and CPU around a resource alert",
    ),
    (
        "GET",
        "/api/metrics/cache",
        "Prompt-cache hit rate and low-hit diagnosis",
    ),
    ("POST", "/api/grader/evaluate", "Run grader on a session"),
    ("GET", "/api/grader/latest", "Latest grader result"),
    (
        "GET",
        "/api/export/atif/trace/{trace_id}",
        "Export trace as ATIF",
    ),
    (
        "GET",
        "/api/export/atif/session/{session_id}",
        "Export session as ATIF",
    ),
    (
        "GET",
        "/api/export/atif/conversation/{conversation_id}",
        "Export conversation as ATIF",
    ),
    (
        "GET",
        "/api/agent-health",
        "Historical Agent activity from SQLite",
    ),
    (
        "GET",
        "/api/agent-process-health",
        "Live Agent process health (see filtered_count)",
    ),
    (
        "DELETE",
        "/api/agent-health/{pid}",
        "Acknowledge an offline agent",
    ),
    (
        "POST",
        "/api/agent-health/{pid}/restart",
        "Restart a hung agent",
    ),
    ("GET", "/api/interruptions", "List interruption events"),
    ("GET", "/api/interruptions/count", "Interruption count"),
    ("GET", "/api/interruptions/stats", "Interruption statistics"),
    (
        "GET",
        "/api/interruptions/session-counts",
        "Counts per session",
    ),
    (
        "GET",
        "/api/interruptions/conversation-counts",
        "Counts per conversation",
    ),
    (
        "GET",
        "/api/interruptions/{interruption_id}",
        "Interruption detail",
    ),
    (
        "POST",
        "/api/interruptions/{interruption_id}/resolve",
        "Mark an interruption resolved",
    ),
    (
        "GET",
        "/api/sessions/{session_id}/interruptions",
        "Interruptions of a session",
    ),
    (
        "GET",
        "/api/conversations/{conversation_id}/interruptions",
        "Interruptions of a conversation",
    ),
    ("GET", "/api/token-savings", "Token savings summary"),
    (
        "GET",
        "/api/token-savings/session/{session_id}",
        "Token savings of a session",
    ),
    ("GET", "/api/security/status", "Security module status"),
    ("GET", "/api/security/summary", "Security event summary"),
    (
        "GET",
        "/api/security/events/count-by",
        "Security event counts",
    ),
    ("GET", "/api/security/events", "Security event list"),
    (
        "GET",
        "/api/security/events/{event_id}",
        "Security event detail",
    ),
    (
        "GET",
        "/api/security/observability/sessions",
        "Security sessions",
    ),
    (
        "GET",
        "/api/security/observability/sessions/{session_id}/runs",
        "Security session runs",
    ),
    (
        "GET",
        "/api/security/observability/timeline",
        "Security timeline",
    ),
    ("GET", "/api/audit/summary", "System audit summary"),
    ("GET", "/api/audit/events", "System audit events"),
    ("GET", "/api/audit/sessions", "System audit sessions"),
    ("GET", "/api/audit/cases", "System audit cases"),
    ("GET", "/api/audit/cases/{case_id}", "Audit case detail"),
    (
        "POST",
        "/api/audit/cases/{case_id}/review",
        "Review an audit case",
    ),
    (
        "GET",
        "/api/audit/cases/{case_id}/containment-plan",
        "Containment plan for a case",
    ),
    (
        "POST",
        "/api/audit/cases/{case_id}/contain",
        "Contain an audit case",
    ),
    ("GET", "/api/enforcement/health", "Enforcer health"),
    (
        "POST",
        "/api/enforcement/bindings",
        "Apply enforcement binding (token required)",
    ),
    (
        "POST",
        "/api/enforcement/file-bindings",
        "Apply file binding (token required)",
    ),
    (
        "POST",
        "/api/enforcement/file-read-bindings",
        "Apply file or directory-tree read-denial binding (token required)",
    ),
    (
        "POST",
        "/api/enforcement/credential-bindings",
        "Apply credential binding (token required)",
    ),
    (
        "GET",
        "/api/enforcement/bindings",
        "List enforcement bindings",
    ),
    (
        "DELETE",
        "/api/enforcement/bindings/{binding_id}",
        "Detach a binding (token required)",
    ),
    (
        "GET",
        "/api/enforcement/violations",
        "List enforcement violations",
    ),
    ("GET", "/api/skill-metrics", "All skill metrics"),
    (
        "GET",
        "/api/skill-metrics/downloads",
        "Skill download counts",
    ),
    ("GET", "/api/skill-metrics/loads", "Skill load counts"),
    ("GET", "/api/skill-metrics/usage-ratio", "Skill usage ratio"),
    (
        "GET",
        "/api/skill-metrics/distribution",
        "Skill usage distribution",
    ),
    ("GET", "/api/skill-metrics/hotness", "Skill hotness ranking"),
    (
        "POST",
        "/api/optimize/sessions/{session_id}/{dimension}",
        "Run optimization analysis",
    ),
    (
        "GET",
        "/api/optimize/sessions/{session_id}/results",
        "Optimization results of a session",
    ),
    (
        "GET",
        "/api/optimize/results",
        "Latest optimization results",
    ),
    ("GET", "/api/optimize/config", "Optimization config"),
    ("POST", "/api/optimize/config", "Update optimization config"),
    (
        "POST",
        "/api/reuse/triage",
        "Label collected trajectories with deterministic rules",
    ),
    ("GET", "/api/reuse/sessions", "List trajectory reuse labels"),
    (
        "POST",
        "/api/reuse/sessions/{session_id}/label",
        "Confirm or override one trajectory label",
    ),
    (
        "POST",
        "/api/reuse/sessions/labels:batch-confirm",
        "Confirm automatic labels in batch",
    ),
    (
        "GET",
        "/api/reuse/label-stats",
        "Acceptance and override statistics by rule",
    ),
    (
        "POST",
        "/api/reuse/judge",
        "Use the configured LLM to label unresolved trajectories (feature-gated)",
    ),
    (
        "GET",
        "/api/preferences",
        "User preference analysis (rule + optional LLM)",
    ),
    (
        "GET",
        "/api/preferences/export",
        "User preferences as Markdown",
    ),
    (
        "GET",
        "/api/preferences/turns",
        "Raw user turns for agent-side LLM reasoning",
    ),
    ("POST", "/api/causal-attribution", "Run causal attribution"),
    ("GET", "/api/trajectories", "List collected trajectories"),
    (
        "GET",
        "/api/trajectories/filters",
        "Trajectory filter values",
    ),
    (
        "GET",
        "/api/trajectories/steps",
        "Steps by derived category, with surrounding context",
    ),
    ("GET", "/api/trajectories/{session_id}", "Trajectory detail"),
    ("GET", "/api/storage/status", "SQLite storage status"),
];

/// GET /api/docs — machine-readable route inventory for integrators, so
/// endpoints are discoverable without reverse-engineering the frontend bundle.
async fn api_docs() -> impl Responder {
    let routes: Vec<serde_json::Value> = API_ROUTES
        .iter()
        .map(|(method, path, description)| {
            serde_json::json!({
                "method": method,
                "path": path,
                "description": description,
            })
        })
        .collect();
    HttpResponse::Ok().json(serde_json::json!({
        "service": "agentsight",
        "routes": routes,
    }))
}

async fn api_not_found() -> impl Responder {
    HttpResponse::NotFound().json(serde_json::json!({
        "error": "not_found",
        "message": "No matching API endpoint; see GET /api/docs for the route list"
    }))
}

/// Builds the JSON body extractor config registered on the server `App`.
///
/// Actix's default rejection is a `text/plain` raw serde message; API
/// consumers expect the structured `{"error":{...}}` envelope, so every
/// `web::Json` failure is rewritten here. Kept as a shared constructor so
/// tests exercise the exact handler used in production.
fn json_extractor_config() -> web::JsonConfig {
    // Generic prefix keeps Rust type names out of the leading text while
    // preserving the serde detail (field/variant names are public API states).
    web::JsonConfig::default().error_handler(|error, _req| {
        // Actix maps an oversized body to 413. Rewriting every failure as 400
        // told clients a valid-but-large body was malformed and made "body too
        // big" indistinguishable from a serde error.
        let oversized = matches!(
            error,
            actix_web::error::JsonPayloadError::Overflow { .. }
                | actix_web::error::JsonPayloadError::OverflowKnownLength { .. }
        );
        let (status, code) = if oversized {
            (
                actix_web::http::StatusCode::PAYLOAD_TOO_LARGE,
                "payload_too_large",
            )
        } else {
            (actix_web::http::StatusCode::BAD_REQUEST, "bad_request")
        };
        extractor_error_with_status(status, code, format!("invalid request body: {error}"))
    })
}

/// Builds the typed path extractor config registered on the server `App`.
///
/// Also turns typed-path failures (e.g. a non-UUID `{binding_id}`) into 400
/// instead of actix's default 404, matching handlers that parse ids manually.
fn path_extractor_config() -> web::PathConfig {
    web::PathConfig::default()
        .error_handler(|error, _req| extractor_error(format!("invalid path parameter: {error}")))
}

/// Builds the typed query extractor config registered on the server `App`.
///
/// `web::Query`'s default rejection is a `text/plain` serde message, so a
/// mistyped query parameter was the one extractor failure that answered with a
/// body no API consumer can parse — `?limit=abc` on a list route returned
/// `Query deserialize error: invalid digit found in string` while the same
/// mistake in a request body or a path got the `{"error":{...}}` envelope.
fn query_extractor_config() -> web::QueryConfig {
    web::QueryConfig::default()
        .error_handler(|error, _req| extractor_error(format!("invalid query parameter: {error}")))
}

/// Wraps an extractor failure into a 400 response with the shared envelope.
fn extractor_error(message: String) -> actix_web::Error {
    extractor_error_with_status(
        actix_web::http::StatusCode::BAD_REQUEST,
        "bad_request",
        message,
    )
}

/// Wraps an extractor failure into the shared error envelope at `status`.
fn extractor_error_with_status(
    status: actix_web::http::StatusCode,
    code: &'static str,
    message: String,
) -> actix_web::Error {
    let response = system_audit::error_response(status, code, &message, false);
    actix_web::error::InternalError::from_response(message, response).into()
}

// ─── Server entry point ───────────────────────────────────────────────────────

fn private_state_dir(storage_path: &Path) -> PathBuf {
    storage_data_dir(storage_path).join(".agentsight-private")
}

/// Directory holding the sibling databases of `storage_path`.
///
/// `serve --db` points at one database file; every other store must follow it
/// into the same directory, otherwise browsing an archived copy mixes its
/// sessions with the live host's interruptions. A bare relative `--db name.db`
/// has an empty parent, which means the current directory (`.`) — resolving it
/// to the system default would reintroduce the mixed-data behaviour.
fn storage_data_dir(storage_path: &Path) -> &Path {
    match storage_path.parent() {
        Some(parent) if parent.as_os_str().is_empty() => Path::new("."),
        Some(parent) => parent,
        None => Path::new("/var/log/sysak/.agentsight"),
    }
}

fn server_database_specs(storage_path: &Path) -> Vec<DatabaseSpec> {
    let base = storage_data_dir(storage_path);
    let private = private_state_dir(storage_path);
    vec![
        DatabaseSpec::new(
            DatabaseId::GenAi,
            storage_path,
            DatabaseAccess::ReadWrite,
            DatabaseCoverage::Full,
        ),
        DatabaseSpec::new(
            DatabaseId::Interruptions,
            base.join(INTERRUPTION_DB_NAME),
            DatabaseAccess::ReadWrite,
            DatabaseCoverage::Full,
        ),
        DatabaseSpec::new(
            DatabaseId::Trajectories,
            base.join(TRAJECTORY_DB_NAME),
            // `serve` reads collected trajectories and also persists
            // optimization LLM trajectories (`opt:<session>`), while `trace`
            // remains the owner of scheduled trajectory maintenance.
            DatabaseAccess::ReadWrite,
            DatabaseCoverage::Partial,
        ),
        DatabaseSpec::new(
            DatabaseId::Optimization,
            base.join(OPTIMIZATION_DB_NAME),
            DatabaseAccess::ReadWrite,
            DatabaseCoverage::Full,
        ),
        DatabaseSpec::new(
            DatabaseId::SecurityAudit,
            private.join(SECURITY_AUDIT_DB_NAME),
            DatabaseAccess::ReadWrite,
            DatabaseCoverage::Partial,
        ),
        DatabaseSpec::new(
            DatabaseId::Enforcement,
            private.join(ENFORCEMENT_DB_NAME),
            DatabaseAccess::ReadWrite,
            DatabaseCoverage::Partial,
        ),
        DatabaseSpec::new(
            DatabaseId::Reuse,
            private.join(REUSE_DB_NAME),
            DatabaseAccess::ReadWrite,
            DatabaseCoverage::Partial,
        ),
        DatabaseSpec::new(
            DatabaseId::Causal,
            private.join(CAUSAL_DB_NAME),
            DatabaseAccess::ReadWrite,
            DatabaseCoverage::Partial,
        ),
        DatabaseSpec::new(
            DatabaseId::Tokenless,
            crate::storage::sqlite::tokenless::default_stats_path(),
            DatabaseAccess::External,
            DatabaseCoverage::External,
        ),
    ]
}

struct ServerMaintenanceStores {
    genai: Option<Arc<GenAISqliteStore>>,
    interruptions: Option<Arc<InterruptionStore>>,
    optimization: Arc<optimize::OptimizeState>,
    security_audit: Arc<AuditStore>,
    reuse: Option<Arc<crate::reuse::ReuseStore>>,
    causal: Option<Arc<causal_store::CausalCaseStore>>,
    enforcement: Arc<EnforcementStore>,
}

fn server_maintenance_schedule(config: &StorageConfig) -> Vec<(DatabaseId, PeriodicStoragePolicy)> {
    [
        (DatabaseId::GenAi, config.genai),
        (DatabaseId::Interruptions, config.interruptions),
        (DatabaseId::Optimization, config.optimization),
        (DatabaseId::SecurityAudit, config.security_audit),
        (DatabaseId::Reuse, config.reuse),
        (DatabaseId::Causal, config.causal),
        (DatabaseId::Enforcement, config.enforcement),
    ]
    .into_iter()
    .filter(|(_, policy)| policy.check_interval_secs > 0)
    .collect()
}

fn server_maintenance_jobs(
    manager: &DatabaseManager,
    config: &StorageConfig,
    stores: ServerMaintenanceStores,
    budget: Arc<crate::storage_budget::StorageBudget>,
) -> Result<Vec<Box<dyn MaintenanceJob>>, DatabaseManagerError> {
    let mut jobs = Vec::new();
    for (id, policy) in server_maintenance_schedule(config) {
        let interval = Duration::from_secs(policy.check_interval_secs);
        let budget = Arc::clone(&budget);
        let job = match id {
            DatabaseId::GenAi => stores.genai.as_ref().map(|capture| {
                let store = manager.open_read_write(id, |path| {
                    GenAISqliteStore::open_maintenance_existing(path, policy, capture)
                })?;
                manager.maintenance_job(id, interval, move || {
                    let limit_mb = budget.effective_limit_mb(id, policy.max_db_size_mb);
                    store
                        .maintain_with_limit_mb(limit_mb)
                        .map(|_| ())
                        .map_err(|error| LifecycleError::MaintenanceJobFailed(error.to_string()))
                })
            }),
            DatabaseId::Interruptions => stores.interruptions.as_ref().map(|store| {
                let store = Arc::clone(store);
                manager.maintenance_job(id, interval, move || {
                    let limit_mb = budget.effective_limit_mb(id, policy.max_db_size_mb);
                    store
                        .purge_old_and_oversized(policy.retention_days, limit_mb)
                        .map(|_| ())
                        .map_err(|error| LifecycleError::MaintenanceJobFailed(error.to_string()))
                })
            }),
            DatabaseId::Optimization => stores.optimization.has_storage().then(|| {
                let state = Arc::clone(&stores.optimization);
                manager.maintenance_job(id, interval, move || {
                    let mut effective = policy;
                    effective.max_db_size_mb = budget.effective_limit_mb(id, policy.max_db_size_mb);
                    state
                        .maintain_storage(effective)
                        .map(|_| ())
                        .map_err(LifecycleError::MaintenanceJobFailed)
                })
            }),
            DatabaseId::SecurityAudit => {
                let store = Arc::clone(&stores.security_audit);
                Some(manager.maintenance_job(id, interval, move || {
                    let limit_mb = budget.effective_limit_mb(id, policy.max_db_size_mb);
                    store
                        .maintain(agentsight_audit::AuditMaintenancePolicy {
                            retention_days: policy.retention_days,
                            max_db_size_mb: limit_mb,
                        })
                        .map(|_| ())
                        .map_err(|error| LifecycleError::MaintenanceJobFailed(error.to_string()))
                }))
            }
            DatabaseId::Reuse => stores.reuse.as_ref().map(|store| {
                let store = Arc::clone(store);
                manager.maintenance_job(id, interval, move || {
                    let limit_mb = budget.effective_limit_mb(id, policy.max_db_size_mb);
                    store
                        .maintain(policy.retention_days, limit_mb)
                        .map(|_| ())
                        .map_err(|error| LifecycleError::MaintenanceJobFailed(error.to_string()))
                })
            }),
            DatabaseId::Causal => stores.causal.as_ref().map(|store| {
                let store = Arc::clone(store);
                manager.maintenance_job(id, interval, move || {
                    let limit_mb = budget.effective_limit_mb(id, policy.max_db_size_mb);
                    store
                        .maintain(causal_store::CausalMaintenancePolicy {
                            retention_days: policy.retention_days,
                            max_db_size_mb: limit_mb,
                        })
                        .map(|_| ())
                        .map_err(|error| LifecycleError::MaintenanceJobFailed(error.to_string()))
                })
            }),
            DatabaseId::Enforcement => {
                let store = Arc::clone(&stores.enforcement);
                Some(manager.maintenance_job(id, interval, move || {
                    let limit_mb = budget.effective_limit_mb(id, policy.max_db_size_mb);
                    store
                        .maintain(policy.retention_days, limit_mb)
                        .map(|_| ())
                        .map_err(|error| LifecycleError::MaintenanceJobFailed(error.to_string()))
                }))
            }
            DatabaseId::Primary
            | DatabaseId::Trajectories
            | DatabaseId::Tokenless
            | DatabaseId::AwAudit => None,
        };
        if let Some(job) = job {
            jobs.push(job?);
        }
    }
    Ok(jobs)
}

fn stop_database_maintenance(manager: &DatabaseManager) {
    if let Err(error) = manager.stop_maintenance() {
        log::warn!("SQLite maintenance worker shutdown failed: {error}");
    }
}

/// Mask a dashboard token for the startup log line: the first eight characters
/// plus a fixed suffix, or `****` when the token is short enough that a preview
/// would reveal all of it. Counts characters rather than bytes so a token set by
/// hand with multi-byte characters cannot split a code point.
fn mask_token(token: &str) -> String {
    let mut chars = token.chars();
    let head: String = chars.by_ref().take(8).collect();
    if chars.next().is_some() {
        format!("{head}****")
    } else {
        "****".to_string()
    }
}

/// Start the API server
///
/// Binds to the given host:port and serves API endpoints + embedded frontend.
/// This function blocks until the server is shut down.
pub async fn run_server(
    host: &str,
    port: u16,
    storage_path: PathBuf,
    auth_config: ServerAuthConfig,
    storage_config: StorageConfig,
    reuse_llm_judge_enabled: bool,
    cmdline_rules: Vec<crate::config::CmdlineRule>,
    config_path: Option<PathBuf>,
) -> std::io::Result<()> {
    let security_observability = SecurityObservabilityConfig::default();
    let tokenless_client = tokenless::QueryClient::from_config_path(config_path.as_deref())
        .map_err(|error| std::io::Error::other(error.to_string()))?
        .map(web::Data::new);
    let storage_base = storage_data_dir(&storage_path);
    let database_manager = Arc::new(
        DatabaseManager::new(
            crate::database::DatabaseRole::Server,
            server_database_specs(&storage_path),
        )
        .map_err(|error| std::io::Error::other(error.to_string()))?,
    );

    let security_store = Arc::new(
        database_manager
            .open_read_write(DatabaseId::SecurityAudit, |path| {
                let parent = path.parent().unwrap_or_else(|| Path::new("."));
                crate::security::open_private_store(parent)
            })
            .map_err(|error| std::io::Error::other(error.to_string()))?,
    );
    let audit_service = Arc::new(AuditService::new(security_store.audit_store()));

    let evaluation_store = Arc::new(
        database_manager
            .open_read_write(DatabaseId::GenAi, EvaluationStore::new_with_path)
            .map_err(|error| std::io::Error::other(error.to_string()))?,
    );

    // Labels sit beside the other private databases: opening tightens the
    // directory to 0700, which is why it must not be the shared data directory.
    let reuse_store = match database_manager.open_read_write(DatabaseId::Reuse, |path| {
        let parent = path.parent().unwrap_or_else(|| Path::new("."));
        crate::reuse::ReuseStore::open_private(parent)
    }) {
        Ok(store) => Some(Arc::new(store)),
        Err(error) => {
            log::warn!("Reuse label store unavailable, labels disabled: {error}");
            None
        }
    };

    // Attribution cases are paid pipeline runs; losing them on restart means
    // paying again for the same answer. Same degrade-don't-die rule as labels.
    let causal_store = match database_manager.open_read_write(DatabaseId::Causal, |path| {
        let parent = path.parent().unwrap_or_else(|| Path::new("."));
        causal_store::CausalCaseStore::open_private(parent)
    }) {
        Ok(store) => Some(Arc::new(store)),
        Err(error) => {
            log::warn!("Causal case store unavailable, results will not persist: {error}");
            None
        }
    };

    let enforcement_client = EnforcementClient::new(capabilities::enforcer_socket_path());
    let enforcement_store = Arc::new(
        database_manager
            .open_read_write(DatabaseId::Enforcement, |path| {
                let parent = path.parent().unwrap_or_else(|| Path::new("."));
                EnforcementStore::open_private(parent)
            })
            .map_err(|error| std::io::Error::other(error.to_string()))?,
    );
    let enforcement = Arc::new(EnforcementCoordinator::new(
        enforcement_client.clone(),
        enforcement_store.as_ref().clone(),
    ));
    let security_coordinator =
        SecurityCoordinator::with_service(enforcement_client, Arc::clone(&audit_service));
    let containment = Arc::new(ContainmentCoordinator::new(
        Arc::clone(&security_store),
        enforcement.clone(),
    ));

    // Initialize dashboard authentication
    let dashboard_auth = Arc::new(DashboardAuth::init(&auth_config, storage_base));
    if dashboard_auth.enabled {
        if let Some(token) = dashboard_auth.read_token_from_file() {
            let masked = mask_token(&token);
            eprintln!(
                "Dashboard auth enabled. Token: {masked}  (use `agentsight dashboard` to view)"
            );
        }
    }

    // Open the selected GenAI database once and share it with every server
    // consumer, including the background health checker.
    let genai_store: Option<Arc<GenAISqliteStore>> = match database_manager
        .open_read_write(DatabaseId::GenAi, |path| {
            GenAISqliteStore::new_with_path(path, storage_config.genai)
        }) {
        Ok(store) => {
            log::info!("GenAI SQLite store initialized");
            Some(Arc::new(store))
        }
        Err(error) => {
            log::warn!("Failed to initialize GenAI store: {error}");
            None
        }
    };

    // Initialize interruption store
    let interruption_store: Option<Arc<InterruptionStore>> = match database_manager
        .open_read_write(DatabaseId::Interruptions, InterruptionStore::new_with_path)
    {
        Ok(store) => {
            log::info!("Interruption store initialized");
            Some(Arc::new(store))
        }
        Err(error) => {
            log::warn!("Failed to open interruption store: {error}");
            None
        }
    };

    // Spin up the background health checker
    let health_store = Arc::new(RwLock::new(HealthStore::new()));
    let mut checker = HealthChecker::new(Arc::clone(&health_store), Duration::from_secs(30))
        .with_cmdline_rules(cmdline_rules);
    if let Some(ref istore) = interruption_store {
        checker = checker.with_interruption_store(Arc::clone(istore));
    }
    if let Some(ref gstore) = genai_store {
        checker = checker.with_genai_store(Arc::clone(gstore));
    }

    // Initialize trajectory store only when the file already exists using
    // `open_read_write_existing` (no TOCTOU create-on-rotation risk, and no
    // empty-DB side-effect in serve mode before collection or optimization runs).
    // Falls back to read-only if an existing file is not writable.
    let trajectory_db_path = storage_data_dir(&storage_path).join(TRAJECTORY_DB_NAME);
    let trajectory_store: Option<Arc<TrajectoryStore>> = match database_manager.open_read_write(
        DatabaseId::Trajectories,
        TrajectoryStore::open_read_write_existing,
    ) {
        Ok(store) => {
            log::info!("Trajectory store initialized");
            Some(Arc::new(store))
        }
        Err(error) => match TrajectoryStore::open_read_only_existing(&trajectory_db_path) {
            Ok(store) => {
                log::warn!(
                    "Trajectory store opened read-only after read-write open failed: {error}"
                );
                Some(Arc::new(store))
            }
            Err(ro_error) => {
                log::debug!("Trajectory store unavailable; endpoints degrade to empty: {ro_error}");
                None
            }
        },
    };

    let optimization_store = match database_manager.open_read_write(
        DatabaseId::Optimization,
        agentsight_opt_store::OptimizationStore::new_with_path,
    ) {
        Ok(store) => Some(store),
        Err(error) => {
            log::warn!("Failed to open optimization store: {error}");
            None
        }
    };
    let optimize_state = optimize::OptimizeState::init(storage_base, optimization_store);

    let storage_budget = Arc::new(
        crate::storage_budget::StorageBudget::new(config_path.clone(), &storage_config)
            // `--db` names the GenAI database; the config-derived path always
            // carries the default name, so the override keeps the served file
            // inside the combined cap.
            .with_genai_path(&storage_path),
    );
    let maintenance_jobs = server_maintenance_jobs(
        &database_manager,
        &storage_config,
        ServerMaintenanceStores {
            genai: genai_store.as_ref().map(Arc::clone),
            interruptions: interruption_store.as_ref().map(Arc::clone),
            optimization: Arc::clone(&optimize_state),
            security_audit: Arc::clone(audit_service.store()),
            reuse: reuse_store.as_ref().map(Arc::clone),
            causal: causal_store.as_ref().map(Arc::clone),
            enforcement: Arc::clone(&enforcement_store),
        },
        Arc::clone(&storage_budget),
    )
    .map_err(|error| std::io::Error::other(error.to_string()))?;
    database_manager
        .start_maintenance(maintenance_jobs)
        .map_err(|error| std::io::Error::other(error.to_string()))?;

    let enforcement_ingestion = match enforcement.start_ingestion() {
        Ok(ingestion) => ingestion,
        Err(error) => {
            stop_database_maintenance(&database_manager);
            return Err(std::io::Error::other(error.to_string()));
        }
    };
    let security_ingestion = match security_coordinator.start() {
        Ok(ingestion) => ingestion,
        Err(error) => {
            stop_enforcement_ingestion(&enforcement, enforcement_ingestion);
            stop_database_maintenance(&database_manager);
            return Err(std::io::Error::other(error.to_string()));
        }
    };
    let containment_reconciler = match containment::start_reconciler(&containment) {
        Ok(worker) => worker,
        Err(error) => {
            stop_security_ingestion(&security_coordinator, security_ingestion);
            stop_enforcement_ingestion(&enforcement, enforcement_ingestion);
            stop_database_maintenance(&database_manager);
            return Err(std::io::Error::other(error.to_string()));
        }
    };

    let data = web::Data::new(AppState {
        storage_path,
        genai_store,
        start_time: Instant::now(),
        health_store,
        interruption_store,
        evaluation_store,
        enforcement: Some(Arc::clone(&enforcement)),
        containment: Some(Arc::clone(&containment)),
        audit_service,
        security_observability,
        auth: dashboard_auth.clone(),
        optimize: Some(optimize_state),
        reuse_store,
        config_path,
        storage_budget,
        reuse_llm_judge_enabled,
        causal_store,
        trajectory_store: Arc::new(RwLock::new(trajectory_store)),
    });
    let storage_status_config = web::Data::new(storage_config);
    let database_manager_data = web::Data::from(Arc::clone(&database_manager));

    let has_frontend = FRONTEND.get_file("index.html").is_some();
    log::info!("AgentSight API server listening on http://{host}:{port}");
    eprintln!("AgentSight API server listening on http://{host}:{port}");
    if has_frontend {
        eprintln!("Dashboard UI: http://{host}:{port}/");
    } else {
        eprintln!(
            "[WARN] Frontend not embedded. Run `npm run build:embed` in dashboard/ then recompile."
        );
    }

    let server = match HttpServer::new(move || {
        // Same-origin only: the dashboard is embedded and served by this very
        // server, so no legitimate consumer needs a foreign origin — while
        // `allow_any_origin` let any visited web page read every response
        // (combined with the loopback bypass, the whole API was
        // cross-origin-readable without a token).
        let cors = Cors::default()
            .allowed_origin_fn(crate::http_origin::cors_allows_origin)
            .allowed_methods(vec!["GET", "DELETE", "POST", "OPTIONS"])
            .allowed_headers(vec!["Content-Type", "Authorization"])
            .max_age(3600);

        let mut app = App::new()
            .wrap(cors)
            .wrap(AuthMiddleware::new(dashboard_auth.clone()))
            .app_data(data.clone())
            .app_data(storage_status_config.clone())
            .app_data(database_manager_data.clone())
            .app_data(json_extractor_config())
            .app_data(path_extractor_config())
            .app_data(query_extractor_config())
            .configure(configure_routes);
        if let Some(client) = &tokenless_client {
            app = app.app_data(client.clone());
        }
        app
    })
    .bind((host, port))
    {
        Ok(server) => server,
        Err(error) => {
            stop_database_maintenance(&database_manager);
            containment::stop_reconciler(&containment, containment_reconciler);
            stop_security_ingestion(&security_coordinator, security_ingestion);
            stop_enforcement_ingestion(&enforcement, enforcement_ingestion);
            return Err(error);
        }
    };

    let health_running = Arc::new(AtomicBool::new(true));
    let health_worker = checker.start(Arc::clone(&health_running));

    // Guide users toward the `dashboard` subcommand when listening on all interfaces
    if host == "0.0.0.0" || host == "::" {
        eprintln!();
        eprintln!("提示：远程访问需要安全组放行 TCP {port}。");
        eprintln!("运行 'agentsight dashboard' 可自动检测并生成配置命令。");
        eprintln!();
    }

    let server_result = server.run().await;

    health_running.store(false, Ordering::SeqCst);
    if health_worker.join().is_err() {
        log::error!("AgentSight health checker panicked during shutdown");
    }
    stop_database_maintenance(&database_manager);
    containment::stop_reconciler(&containment, containment_reconciler);
    stop_security_ingestion(&security_coordinator, security_ingestion);
    stop_enforcement_ingestion(&enforcement, enforcement_ingestion);
    server_result
}

fn stop_security_ingestion(
    coordinator: &SecurityCoordinator,
    ingestion: std::thread::JoinHandle<()>,
) {
    coordinator.stop();
    if ingestion.join().is_err() {
        log::error!("AgentSight security ingestion worker panicked during shutdown");
    }
}

fn stop_enforcement_ingestion(
    coordinator: &EnforcementCoordinator,
    ingestion: std::thread::JoinHandle<()>,
) {
    coordinator.stop_ingestion();
    if ingestion.join().is_err() {
        log::error!("AgentSight enforcement ingestion worker panicked during shutdown");
    }
}

#[cfg(test)]
mod tests {
    use super::mask_token;
    use std::path::PathBuf;
    use std::sync::{Arc, RwLock};
    use std::time::Instant;

    use actix_web::http::StatusCode;
    use actix_web::test as awtest;
    use actix_web::{App, web};

    use crate::grader::EvaluationStore;
    use crate::health::HealthStore;

    #[test]
    fn storage_data_dir_default_matches_legacy_layout() {
        // Without `--db`, serve opens the default GenAI DB; every sibling store
        // must resolve to the historical directory so this change is a no-op
        // for existing deployments.
        let default_db = crate::storage::sqlite::GenAISqliteStore::default_path();
        assert_eq!(
            super::storage_data_dir(&default_db),
            std::path::Path::new("/var/log/sysak/.agentsight"),
        );
    }

    #[test]
    fn storage_data_dir_follows_absolute_db() {
        let db = PathBuf::from("/backup/2026/genai_events.db");
        assert_eq!(
            super::storage_data_dir(&db),
            std::path::Path::new("/backup/2026"),
        );
    }

    #[test]
    fn storage_data_dir_keeps_relative_db_in_cwd() {
        // A bare relative `--db archived.db` must keep its siblings next to it
        // (current directory), not fall back to the system directory.
        let db = PathBuf::from("archived.db");
        assert_eq!(super::storage_data_dir(&db), std::path::Path::new("."));
    }

    use super::auth::DashboardAuth;
    use super::{
        AppState, SecurityObservabilityConfig, TrajectoryStore, configure_routes,
        json_extractor_config, path_extractor_config, private_state_dir, query_extractor_config,
        serve_frontend, serve_frontend_root,
    };
    use crate::config::{ServerAuthConfig, StorageConfig};

    #[test]
    fn security_observability_config_defaults_to_five_seconds() {
        let config = SecurityObservabilityConfig::default();

        assert_eq!(config.timeout_ms, 5_000);
    }

    #[test]
    fn private_state_uses_a_dedicated_sibling_directory() {
        assert_eq!(
            private_state_dir(std::path::Path::new("/tmp/agentsight.db")),
            std::path::Path::new("/tmp/.agentsight-private")
        );
    }

    #[test]
    fn server_maintenance_job_ids_are_unique_and_writable() {
        let config = StorageConfig::default();
        let ids: Vec<_> = super::server_maintenance_schedule(&config)
            .into_iter()
            .map(|(id, _)| id)
            .collect();
        let unique: std::collections::HashSet<_> = ids.iter().copied().collect();

        assert_eq!(ids.len(), 7);
        assert_eq!(unique.len(), ids.len());
        for excluded in [
            crate::database::DatabaseId::Primary,
            crate::database::DatabaseId::Trajectories,
            crate::database::DatabaseId::Tokenless,
        ] {
            assert!(!unique.contains(&excluded));
        }

        let specs = super::server_database_specs(std::path::Path::new("/tmp/genai.db"));
        for id in ids {
            let spec = specs.iter().find(|spec| spec.id == id).unwrap();
            assert_eq!(spec.access, crate::database::DatabaseAccess::ReadWrite);
        }
    }

    #[test]
    fn server_maintenance_skips_zero_interval_policy() {
        let mut config = StorageConfig::default();
        config.reuse.check_interval_secs = 0;

        let ids: Vec<_> = super::server_maintenance_schedule(&config)
            .into_iter()
            .map(|(id, _)| id)
            .collect();

        assert_eq!(ids.len(), 6);
        assert!(!ids.contains(&crate::database::DatabaseId::Reuse));
    }

    #[test]
    fn trajectory_store_returns_some_when_already_set() {
        let store = TrajectoryStore::new_with_path(std::path::Path::new(":memory:")).unwrap();
        let state = test_app_state_with_trajectory_store(store);

        assert!(state.trajectory_store().is_some());
    }

    #[test]
    fn trajectory_store_returns_none_when_not_set_and_db_missing() {
        let state = test_app_state(0);
        // The default db path (/var/log/sysak/.agentsight/trajectories.db)
        // should not exist in CI, so lazy loading returns None.
        if crate::config::default_base_path()
            .join("trajectories.db")
            .exists()
        {
            return; // db exists, can't test the "missing" path
        }

        assert!(state.trajectory_store().is_none());
    }

    #[test]
    fn writable_trajectory_store_upgrades_lazy_read_only_handle_and_creates_when_missing() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join(super::TRAJECTORY_DB_NAME);

        // 1) Starting without trajectories.db: browse stays non-creating, while
        // writable_trajectory_store creates and memoizes the store.
        let state = test_app_state_at(dir.path().join("genai.db"));
        assert!(state.trajectory_store().is_none());
        assert!(!db_path.exists());

        let writable = state
            .writable_trajectory_store()
            .expect("writable open should create trajectories.db");
        assert!(db_path.exists());
        assert!(state.trajectory_store().is_some());
        drop(writable);

        // 2) Starting with an existing DB opened lazily read-only first:
        // writable_trajectory_store upgrades the handle so writes succeed.
        let state = test_app_state_at(dir.path().join("genai.db"));
        let ro = state
            .trajectory_store()
            .expect("lazy read-only open should succeed on existing trajectories.db");
        let rec = agentsight_trajectory_collector::TrajectoryRecord {
            session_id: "opt:probe".to_string(),
            schema_version: "ATIF-v1.7".to_string(),
            agent_name: "agentsight-opt".to_string(),
            model_name: None,
            num_steps: 0,
            total_prompt_tokens: None,
            total_completion_tokens: None,
            start_time: None,
            end_time: None,
            first_user_message: None,
            last_user_message: None,
            atif_json: "{}".to_string(),
            project: "probe".to_string(),
            source: "agentsight-opt".to_string(),
            is_subagent: false,
            file_path: String::new(),
            file_size: 0,
            file_mtime_ns: 0,
        };
        assert!(
            ro.upsert_trajectory(&rec).is_err(),
            "lazy trajectory_store() stays read-only"
        );
        let rw = state
            .writable_trajectory_store()
            .expect("writable open should succeed on existing DB");
        let rw_cached = state
            .writable_trajectory_store()
            .expect("subsequent writable_trajectory_store should reuse cached handle");
        assert!(
            Arc::ptr_eq(&rw, &rw_cached),
            "writable_trajectory_store must memoize the upgraded handle instead of reopening"
        );
        rw.upsert_trajectory(&rec)
            .expect("writable handle must persist trajectory rows");
        assert!(
            state
                .trajectory_store()
                .unwrap()
                .get("opt:probe")
                .unwrap()
                .is_some()
        );
    }

    #[actix_web::test]
    async fn configure_routes_registers_security_routes_before_static_fallback() {
        let app = awtest::init_service(
            App::new()
                .app_data(test_app_state(0))
                .configure(configure_routes),
        )
        .await;
        let request = awtest::TestRequest::get()
            .uri("/api/security/summary?limit=bad")
            .to_request();

        let response = awtest::call_service(&app, request).await;

        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
    }

    #[actix_web::test]
    async fn audit_read_filters_reject_unknown_closed_set_tokens() {
        // `status` / `event_type` / `result` each have a closed set of writers
        // (`risk_status`, `EventMetadata::from_event`), so a typo can never
        // match a row: answering an empty 200 made it indistinguishable from a
        // genuinely empty result.
        let app = awtest::init_service(
            App::new()
                .app_data(test_app_state(0))
                .configure(configure_routes),
        )
        .await;

        for uri in [
            "/api/audit/cases?status=oepn",
            "/api/audit/events?event_type=file_actions",
            "/api/audit/events?result=bloked",
            "/api/audit/summary?event_type=file_actions",
            "/api/audit/sessions?result=bloked",
        ] {
            let response =
                awtest::call_service(&app, awtest::TestRequest::get().uri(uri).to_request()).await;
            assert_eq!(response.status(), StatusCode::BAD_REQUEST, "{uri}");
        }

        // Valid tokens still filter; the in-memory store is simply empty.
        for uri in [
            "/api/audit/cases?status=open",
            "/api/audit/events?event_type=file_action",
            "/api/audit/events?result=blocked",
            "/api/audit/summary?event_type=file_action",
            "/api/audit/sessions?result=blocked",
        ] {
            let response =
                awtest::call_service(&app, awtest::TestRequest::get().uri(uri).to_request()).await;
            assert_eq!(response.status(), StatusCode::OK, "{uri}");
        }
    }

    #[actix_web::test]
    async fn audit_cases_reject_event_filters_they_cannot_apply() {
        // `/audit/cases` reads the correlated `risk_cases` table, and its store
        // query takes only `agent_id`, `status` and `blocked`. The event-level
        // fields are shared through `AuditQuery`, so they were accepted and
        // dropped: `/api/audit/cases?event_type=file_action` answered every case
        // with a 200, indistinguishable from a filtered result.
        let app = awtest::init_service(
            App::new()
                .app_data(test_app_state(0))
                .configure(configure_routes),
        )
        .await;

        for uri in [
            "/api/audit/cases?event_type=file_action",
            "/api/audit/cases?result=blocked",
            "/api/audit/cases?policy_id=policy-1",
            "/api/audit/cases?session_id=session-1",
            "/api/audit/cases?binding_id=00000000-0000-0000-0000-000000000001",
            "/api/audit/cases?start_ns=1000&end_ns=2000",
        ] {
            let response =
                awtest::call_service(&app, awtest::TestRequest::get().uri(uri).to_request()).await;
            assert_eq!(response.status(), StatusCode::BAD_REQUEST, "{uri}");
            let body: serde_json::Value = awtest::read_body_json(response).await;
            let message = body["error"]["message"]
                .as_str()
                .unwrap_or_default()
                .to_string();
            assert!(
                message.contains("/api/audit/events"),
                "{uri} must point at the endpoint that applies the filter, got: {message}"
            );
        }

        // Controls: the filters the case query does apply still answer 200.
        for uri in [
            "/api/audit/cases?status=open",
            "/api/audit/cases?agent_id=agent-1",
            "/api/audit/cases?blocked=true",
            "/api/audit/cases?limit=10&offset=0",
        ] {
            let response =
                awtest::call_service(&app, awtest::TestRequest::get().uri(uri).to_request()).await;
            assert_eq!(response.status(), StatusCode::OK, "{uri}");
        }
    }

    #[actix_web::test]
    async fn audit_event_endpoints_reject_case_filters_they_cannot_apply() {
        // `status` and `blocked` filter correlated cases, which only
        // `/audit/cases` reads. The event endpoints share `AuditQuery` but
        // their store filter has no parameter for either, so the pair was
        // accepted and dropped: a filtered request answered the unfiltered
        // events with a 200.
        let app = awtest::init_service(
            App::new()
                .app_data(test_app_state(0))
                .configure(configure_routes),
        )
        .await;

        for uri in [
            "/api/audit/events?status=open",
            "/api/audit/events?blocked=true",
            "/api/audit/sessions?status=open",
            "/api/audit/summary?blocked=true",
        ] {
            let response =
                awtest::call_service(&app, awtest::TestRequest::get().uri(uri).to_request()).await;
            assert_eq!(response.status(), StatusCode::BAD_REQUEST, "{uri}");
            let body: serde_json::Value = awtest::read_body_json(response).await;
            let message = body["error"]["message"]
                .as_str()
                .unwrap_or_default()
                .to_string();
            assert!(
                message.contains("/api/audit/cases"),
                "{uri} must point at the endpoint that applies the filter, got: {message}"
            );
        }

        // Controls: the event filters the three endpoints do apply still
        // answer 200, and the endpoint named by the rejection keeps its own
        // case filters.
        for uri in [
            "/api/audit/events?event_type=file_action",
            "/api/audit/events?result=blocked",
            "/api/audit/sessions?agent_id=agent-1",
            "/api/audit/summary?event_type=file_action&limit=5",
            "/api/audit/cases?status=open&blocked=true",
        ] {
            let response =
                awtest::call_service(&app, awtest::TestRequest::get().uri(uri).to_request()).await;
            assert_eq!(response.status(), StatusCode::OK, "{uri}");
        }
    }

    #[actix_web::test]
    async fn api_docs_lists_routes_and_not_found_points_to_it() {
        let app = awtest::init_service(
            App::new()
                .app_data(test_app_state(0))
                .configure(configure_routes),
        )
        .await;

        let response = awtest::call_service(
            &app,
            awtest::TestRequest::get().uri("/api/docs").to_request(),
        )
        .await;
        assert_eq!(response.status(), StatusCode::OK);
        let body: serde_json::Value =
            serde_json::from_slice(&awtest::read_body(response).await).unwrap();
        let routes = body["routes"].as_array().unwrap();
        assert!(routes.len() >= 50, "route inventory should be complete");
        let paths: Vec<&str> = routes.iter().filter_map(|r| r["path"].as_str()).collect();
        for expected in [
            "/api/sessions",
            "/api/token-savings",
            "/api/agent-health",
            "/api/security/summary",
            "/api/storage/status",
            "/api/reuse/triage",
            "/api/reuse/sessions",
            "/api/reuse/sessions/{session_id}/label",
            "/api/reuse/sessions/labels:batch-confirm",
            "/api/reuse/label-stats",
            "/api/reuse/judge",
            "/api/docs",
        ] {
            assert!(paths.contains(&expected), "missing {expected} in /api/docs");
        }

        // The /api fallback must point integrators to the route list.
        let response = awtest::call_service(
            &app,
            awtest::TestRequest::get()
                .uri("/api/v1/metrics")
                .to_request(),
        )
        .await;
        assert_eq!(response.status(), StatusCode::NOT_FOUND);
        let body: serde_json::Value =
            serde_json::from_slice(&awtest::read_body(response).await).unwrap();
        assert!(
            body["message"].as_str().unwrap().contains("/api/docs"),
            "404 fallback should reference /api/docs"
        );
    }

    #[actix_web::test]
    async fn configure_routes_registers_enforcement_routes() {
        let app = awtest::init_service(
            App::new()
                .app_data(test_app_state(0))
                .configure(configure_routes),
        )
        .await;
        let request = awtest::TestRequest::get()
            .uri("/api/enforcement/health")
            .to_request();

        let response = awtest::call_service(&app, request).await;

        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);

        let request = awtest::TestRequest::post()
            .uri("/api/enforcement/file-bindings")
            .insert_header(("content-type", "application/json"))
            .set_payload("{")
            .to_request();

        let response = awtest::call_service(&app, request).await;

        assert_eq!(response.status(), StatusCode::BAD_REQUEST);

        let binding = r#"{"agent_id":"qoder","root_pid":1,"path":"/tmp/secret","deny_read":true}"#;
        let request = awtest::TestRequest::post()
            .uri("/api/enforcement/file-bindings")
            .insert_header(("content-type", "application/json"))
            .set_payload(binding)
            .to_request();
        let response = awtest::call_service(&app, request).await;
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        let body: serde_json::Value = awtest::read_body_json(response).await;
        assert_eq!(body["error"]["code"], "file_read_route_required");

        // Without an enforcer the registered read route reports 503, never 404.
        let request = awtest::TestRequest::post()
            .uri("/api/enforcement/file-read-bindings")
            .insert_header(("content-type", "application/json"))
            .set_payload(binding)
            .to_request();
        let response = awtest::call_service(&app, request).await;
        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
    }

    /// Asserts the response is a 400 carrying the structured error envelope
    /// produced by the extractor error handlers (issues #2372/#2392).
    async fn assert_bad_request_envelope<B>(
        response: actix_web::dev::ServiceResponse<B>,
        message_fragment: &str,
    ) where
        B: actix_web::body::MessageBody,
    {
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        assert_eq!(
            response
                .headers()
                .get(actix_web::http::header::CONTENT_TYPE)
                .expect("content-type header"),
            "application/json"
        );
        let body: serde_json::Value = awtest::read_body_json(response).await;
        assert_eq!(body["error"]["code"], "bad_request");
        assert_eq!(body["error"]["retryable"], false);
        let message = body["error"]["message"].as_str().unwrap_or_default();
        assert!(
            message.contains(message_fragment),
            "message {message:?} does not contain {message_fragment:?}"
        );
    }

    #[actix_web::test]
    async fn review_json_extractor_errors_return_error_envelope() {
        let app = awtest::init_service(
            App::new()
                .app_data(test_app_state(0))
                .app_data(json_extractor_config())
                .app_data(path_extractor_config())
                .configure(configure_routes),
        )
        .await;
        let uri = "/api/audit/cases/00000000-0000-0000-0000-000000000000/review";

        let missing_field = awtest::TestRequest::post()
            .uri(uri)
            .insert_header(("content-type", "application/json"))
            .set_payload("{}")
            .to_request();
        let response = awtest::call_service(&app, missing_field).await;
        assert_bad_request_envelope(response, "missing field").await;

        let invalid_variant = awtest::TestRequest::post()
            .uri(uri)
            .insert_header(("content-type", "application/json"))
            .set_payload(r#"{"status":"bogus"}"#)
            .to_request();
        let response = awtest::call_service(&app, invalid_variant).await;
        assert_bad_request_envelope(response, "unknown variant").await;
    }

    /// Actix rejects a JSON body above the configured limit with 413, but the
    /// shared error handler rewrote every JSON failure as 400. A client could
    /// not tell "body too large" from malformed JSON.
    #[actix_web::test]
    async fn oversized_json_bodies_return_payload_too_large() {
        let app = awtest::init_service(
            App::new()
                .app_data(test_app_state(0))
                .app_data(json_extractor_config())
                .app_data(path_extractor_config())
                .configure(configure_routes),
        )
        .await;
        let uri = "/api/audit/cases/00000000-0000-0000-0000-000000000000/review";
        let payload = "x".repeat(2 * 1024 * 1024 + 1);

        let request = awtest::TestRequest::post()
            .uri(uri)
            .insert_header(("content-type", "application/json"))
            .set_payload(payload.into_bytes())
            .to_request();
        let response = awtest::call_service(&app, request).await;

        assert_eq!(
            response.status(),
            actix_web::http::StatusCode::PAYLOAD_TOO_LARGE
        );
        let body: serde_json::Value = awtest::read_body_json(response).await;
        assert_eq!(body["error"]["code"], "payload_too_large");
    }

    #[actix_web::test]
    async fn enforcement_json_extractor_error_returns_error_envelope() {
        let app = awtest::init_service(
            App::new()
                .app_data(test_app_state(0))
                .app_data(json_extractor_config())
                .app_data(path_extractor_config())
                .configure(configure_routes),
        )
        .await;
        let request = awtest::TestRequest::post()
            .uri("/api/enforcement/bindings")
            .insert_header(("content-type", "application/json"))
            .set_payload("{}")
            .to_request();

        let response = awtest::call_service(&app, request).await;

        assert_bad_request_envelope(response, "invalid request body").await;
    }

    #[actix_web::test]
    async fn enforcement_path_extractor_error_returns_error_envelope() {
        let app = awtest::init_service(
            App::new()
                .app_data(test_app_state(0))
                .app_data(json_extractor_config())
                .app_data(path_extractor_config())
                .configure(configure_routes),
        )
        .await;
        // Without the PathConfig handler actix answers 404 here; 400 matches
        // handlers that parse path ids manually (e.g. audit case_detail).
        let request = awtest::TestRequest::delete()
            .uri("/api/enforcement/bindings/not-a-uuid")
            .to_request();

        let response = awtest::call_service(&app, request).await;

        assert_bad_request_envelope(response, "invalid path parameter").await;
    }

    #[actix_web::test]
    async fn query_extractor_errors_return_error_envelope() {
        let app = awtest::init_service(
            App::new()
                .app_data(test_app_state(0))
                .app_data(json_extractor_config())
                .app_data(path_extractor_config())
                .app_data(query_extractor_config())
                .configure(configure_routes),
        )
        .await;
        // Without the QueryConfig handler actix answers `text/plain` with the
        // raw serde message, so a client that parses the shared error envelope
        // (and reads `error.code`) loses the reason for the 400.
        let request = awtest::TestRequest::get()
            .uri("/api/interruptions?limit=abc")
            .to_request();

        let response = awtest::call_service(&app, request).await;

        assert_bad_request_envelope(response, "invalid query parameter").await;
    }

    #[actix_web::test]
    async fn frontend_routes_handle_root_and_tail_paths() {
        let app = awtest::init_service(
            App::new()
                .service(serve_frontend_root)
                .service(serve_frontend),
        )
        .await;

        let root =
            awtest::call_service(&app, awtest::TestRequest::get().uri("/").to_request()).await;
        let tail = awtest::call_service(
            &app,
            awtest::TestRequest::get().uri("/missing").to_request(),
        )
        .await;

        assert!(root.status().is_success() || root.status() == StatusCode::NOT_FOUND);
        assert!(tail.status().is_success() || tail.status() == StatusCode::NOT_FOUND);
    }

    pub(super) fn test_app_state(timeout_ms: u64) -> web::Data<AppState> {
        test_app_state_with_path(PathBuf::from(":memory:"), timeout_ms)
    }

    fn test_app_state_at(storage_path: PathBuf) -> web::Data<AppState> {
        test_app_state_with_path(storage_path, 0)
    }

    fn test_app_state_with_path(storage_path: PathBuf, timeout_ms: u64) -> web::Data<AppState> {
        let auth_config = ServerAuthConfig { enabled: false };
        let auth = Arc::new(DashboardAuth::init(
            &auth_config,
            std::path::Path::new("/tmp"),
        ));
        web::Data::new(AppState {
            storage_path,
            genai_store: None,
            start_time: Instant::now(),
            health_store: Arc::new(RwLock::new(HealthStore::new())),
            interruption_store: None,
            evaluation_store: Arc::new(
                EvaluationStore::new_with_path(std::path::Path::new(":memory:")).unwrap(),
            ),
            enforcement: None,
            containment: None,
            audit_service: Arc::new(agentsight_audit::AuditService::new(
                crate::security::SecurityStore::open_in_memory()
                    .unwrap()
                    .audit_store(),
            )),
            security_observability: SecurityObservabilityConfig { timeout_ms },
            auth,
            optimize: None,
            reuse_store: None,
            reuse_llm_judge_enabled: false,
            causal_store: None,
            config_path: None,
            storage_budget: Arc::new(crate::storage_budget::StorageBudget::new(
                None,
                &crate::config::StorageConfig::default(),
            )),
            trajectory_store: Arc::new(RwLock::new(None)),
        })
    }

    #[test]
    fn concurrent_storage_config_requests_keep_the_config_readable() {
        let directory = tempfile::tempdir().unwrap();
        let config_path = directory.path().join("config.json");
        std::fs::write(
            &config_path,
            serde_json::json!({"storage": {}, "fixture": "x".repeat(16 * 1024)}).to_string(),
        )
        .unwrap();
        let mut state = test_app_state(0).into_inner();
        Arc::get_mut(&mut state).unwrap().config_path = Some(config_path.clone());
        let data = web::Data::from(state);
        let barrier = std::sync::Barrier::new(4);

        // Each in-process app models one worker with the same production
        // application data. No listener, socket or background service starts.
        let statuses = std::thread::scope(|scope| {
            let workers: Vec<_> = (0..4)
                .map(|worker_index| {
                    let data = data.clone();
                    let barrier = &barrier;
                    scope.spawn(move || {
                        actix_web::rt::System::new().block_on(async move {
                            let app = awtest::init_service(
                                App::new()
                                    .app_data(data)
                                    .service(super::storage_status::post_storage_config),
                            )
                            .await;
                            barrier.wait();
                            let mut statuses = Vec::new();
                            for index in 0..16 {
                                let request = awtest::TestRequest::post()
                                    .uri("/storage/config")
                                    .set_json(serde_json::json!({
                                        "max_total_size_mb": 900 + worker_index * 100 + index % 4
                                    }))
                                    .to_request();
                                statuses.push(awtest::call_service(&app, request).await.status());
                            }
                            statuses
                        })
                    })
                })
                .collect();
            workers
                .into_iter()
                .flat_map(|worker| worker.join().unwrap())
                .collect::<Vec<_>>()
        });

        assert!(
            statuses.iter().all(|status| *status == StatusCode::OK),
            "valid concurrent settings requests must succeed: {statuses:?}"
        );
        let saved: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&config_path).unwrap()).unwrap();
        assert!(
            [903, 1003, 1103, 1203]
                .contains(&saved["storage"]["max_total_size_mb"].as_u64().unwrap()),
            "the last complete worker write must win"
        );
        assert_eq!(saved["fixture"], "x".repeat(16 * 1024));
        assert_eq!(std::fs::read_dir(directory.path()).unwrap().count(), 1);
    }

    #[test]
    fn storage_config_request_preserves_symlink_target_and_permissions() {
        use std::os::unix::fs::{PermissionsExt, symlink};

        let directory = tempfile::tempdir().unwrap();
        let target_path = directory.path().join("real.json");
        let config_path = directory.path().join("config.json");
        std::fs::write(
            &target_path,
            r#"{"storage":{"max_total_size_mb":2200},"keep":1}"#,
        )
        .unwrap();
        std::fs::set_permissions(&target_path, std::fs::Permissions::from_mode(0o600)).unwrap();
        symlink(&target_path, &config_path).unwrap();

        let mut state = test_app_state(0).into_inner();
        Arc::get_mut(&mut state).unwrap().config_path = Some(config_path.clone());
        let data = web::Data::from(state);
        actix_web::rt::System::new().block_on(async move {
            let app = awtest::init_service(
                App::new()
                    .app_data(data)
                    .service(super::storage_status::post_storage_config),
            )
            .await;
            let request = awtest::TestRequest::post()
                .uri("/storage/config")
                .set_json(serde_json::json!({"max_total_size_mb": 2000}))
                .to_request();
            let response = awtest::call_service(&app, request).await;
            assert_eq!(response.status(), StatusCode::OK);
        });

        assert_eq!(std::fs::read_link(&config_path).unwrap(), target_path);
        let saved: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&target_path).unwrap()).unwrap();
        assert_eq!(saved["storage"]["max_total_size_mb"], 2000);
        assert_eq!(saved["keep"], 1);
        assert_eq!(
            std::fs::metadata(&target_path)
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o600
        );
        assert_eq!(std::fs::read_dir(directory.path()).unwrap().count(), 2);
    }

    fn test_app_state_with_trajectory_store(store: TrajectoryStore) -> web::Data<AppState> {
        let auth_config = ServerAuthConfig { enabled: false };
        let auth = Arc::new(DashboardAuth::init(
            &auth_config,
            std::path::Path::new("/tmp"),
        ));
        web::Data::new(AppState {
            storage_path: PathBuf::from(":memory:"),
            genai_store: None,
            start_time: Instant::now(),
            health_store: Arc::new(RwLock::new(HealthStore::new())),
            interruption_store: None,
            evaluation_store: Arc::new(
                EvaluationStore::new_with_path(std::path::Path::new(":memory:")).unwrap(),
            ),
            enforcement: None,
            containment: None,
            audit_service: Arc::new(agentsight_audit::AuditService::new(
                crate::security::SecurityStore::open_in_memory()
                    .unwrap()
                    .audit_store(),
            )),
            security_observability: SecurityObservabilityConfig { timeout_ms: 0 },
            auth,
            optimize: None,
            reuse_store: None,
            reuse_llm_judge_enabled: false,
            causal_store: None,
            config_path: None,
            storage_budget: Arc::new(crate::storage_budget::StorageBudget::new(
                None,
                &crate::config::StorageConfig::default(),
            )),
            trajectory_store: Arc::new(RwLock::new(Some(Arc::new(store)))),
        })
    }

    pub(super) fn test_app_state_with_genai_store(
        store: crate::storage::sqlite::GenAISqliteStore,
    ) -> web::Data<AppState> {
        let auth_config = ServerAuthConfig { enabled: false };
        let auth = Arc::new(DashboardAuth::init(
            &auth_config,
            std::path::Path::new("/tmp"),
        ));
        web::Data::new(AppState {
            storage_path: PathBuf::from(":memory:"),
            genai_store: Some(Arc::new(store)),
            start_time: Instant::now(),
            health_store: Arc::new(RwLock::new(HealthStore::new())),
            interruption_store: None,
            evaluation_store: Arc::new(
                EvaluationStore::new_with_path(std::path::Path::new(":memory:")).unwrap(),
            ),
            enforcement: None,
            containment: None,
            audit_service: Arc::new(agentsight_audit::AuditService::new(
                crate::security::SecurityStore::open_in_memory()
                    .unwrap()
                    .audit_store(),
            )),
            security_observability: SecurityObservabilityConfig { timeout_ms: 0 },
            auth,
            optimize: None,
            reuse_store: None,
            reuse_llm_judge_enabled: false,
            causal_store: None,
            config_path: None,
            storage_budget: Arc::new(crate::storage_budget::StorageBudget::new(
                None,
                &crate::config::StorageConfig::default(),
            )),
            trajectory_store: Arc::new(RwLock::new(None)),
        })
    }

    /// Audit scenario for the turns endpoint (issue #4475): five complete
    /// main-flow llm_call events one minute apart, `limit=3` — the response
    /// must carry the newest three turns, newest first, per the endpoint's
    /// documented contract. The pre-fix handler iterated the store's
    /// chronological rows forward and answered with the oldest three.
    #[actix_web::test]
    async fn preference_turns_return_newest_unique_turns_first() {
        let path =
            std::env::temp_dir().join(format!("test_pref_turns_order_{}.db", std::process::id()));
        let _ = std::fs::remove_file(&path);
        let store = crate::storage::sqlite::GenAISqliteStore::new_with_path(
            &path,
            crate::config::PeriodicStoragePolicy::default(),
        )
        .unwrap();

        // Seed the store through its file with a second connection: the
        // server test cannot reach the store's private conn field, and raw
        // SQL needs none of the batch machinery.
        {
            let conn = rusqlite::Connection::open(&path).unwrap();
            let minute = 60_000_000_000_i64;
            let now = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos() as i64;
            for i in 0..5_i64 {
                let ts = now - (4 - i) * minute;
                conn.execute(
                    "INSERT INTO genai_events (\
                     call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns,\
                     provider, model, input_tokens, output_tokens, total_tokens,\
                     session_id, trace_id, conversation_id, agent_name, pid,\
                     status, tool_call_ids, event_json, process_name, user_query, call_kind\
                     ) VALUES (?1,'llm_call',?2,?3,?4,'openai','gpt-4',10,10,20,\
                     'sess-t','trace-t','conv-t','agent-a',1,'complete','[]','[]','proc-a',?5,'main')",
                    rusqlite::params![
                        format!("pt-{i}"),
                        ts,
                        ts + 1_000,
                        1_000,
                        format!("turn {}", i + 1)
                    ],
                )
                .unwrap();
            }
        }

        let app = awtest::init_service(
            App::new()
                .app_data(test_app_state_with_genai_store(store))
                .configure(configure_routes),
        )
        .await;

        let response = awtest::call_service(
            &app,
            awtest::TestRequest::get()
                .uri("/api/preferences/turns?source=genai&limit=3&window_days=1")
                .to_request(),
        )
        .await;
        assert_eq!(response.status(), StatusCode::OK);
        let body: serde_json::Value =
            serde_json::from_slice(&awtest::read_body(response).await).unwrap();
        let turns: Vec<&str> = body["turns"]
            .as_array()
            .unwrap()
            .iter()
            .map(|t| t.as_str().unwrap())
            .collect();
        assert_eq!(turns, vec!["turn 5", "turn 4", "turn 3"]);
        assert_eq!(body["turns_count"].as_u64(), Some(3));
        assert_eq!(body["source"].as_str(), Some("genai"));

        // The shared selection used by both handler twins is exercised on
        // its own in preferences::api tests (the macOS twin is cfg-gated
        // off Linux); this end-to-end check pins the Linux wiring to it.
        let _ = std::fs::remove_file(&path);
    }

    /// The dashboard token may be set by hand in `.dashboard_token`; slicing it
    /// by bytes panicked on the startup log line whenever the token contained a
    /// multi-byte character at byte 8.
    #[test]
    fn mask_token_keeps_multi_byte_tokens_masked() {
        assert_eq!(
            mask_token("密碼短語密碼短語密碼短語"),
            "密碼短語密碼短語****"
        );
        assert_eq!(mask_token("123456789"), "12345678****");
        assert_eq!(mask_token("12345678"), "****");
        assert_eq!(mask_token("密碼"), "****");
    }
}
