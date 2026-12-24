use crate::audit::{AuditEntry, fallback_query_mode, sanitized_query_path};
use crate::error::{MemoryError, Result};
use crate::index::SearchHit;
use crate::service::MemoryService;

const TOOL: &str = "memory_search";

fn audit_index_error(
    svc: &MemoryService,
    mode: &str,
    query: &str,
    error: MemoryError,
) -> MemoryError {
    svc.audit_log(
        AuditEntry::new(TOOL)
            .path(sanitized_query_path(mode, query))
            .error(error.to_string()),
    );
    if crate::index::store::is_row_decode_error(&error) && mode != "hybrid" {
        let table = if mode == "vector" {
            "files_vec"
        } else {
            "files/files_fts"
        };
        if let Some(index) = svc.index.as_ref() {
            tracing::error!(
                "memory search row decode failed (backend={mode}, table={table}, db={}): {error}; {}",
                index.db_path().display(),
                crate::index::store::ROW_DECODE_RECOVERY
            );
        }
    }
    error
}

/// Tier B: search the memory store.
///
/// `mode` controls the search algorithm:
/// - `"bm25"` (default): FTS5 keyword search.
/// - `"vector"`: dense embedding cosine similarity (requires embedding config).
/// - `"hybrid"`: reciprocal rank fusion of BM25 + vector results.
///
/// `category` filters results to a specific fact category (e.g. "lesson",
/// "interest"). When empty, all categories are included. On the bm25 paths the
/// filter is applied in SQL before the `top_k` limit, so a category that ranks
/// below the unfiltered window still fills it; the vector/hybrid paths have no
/// SQL to push it into and still filter afterwards (see `filter_by_category`).
///
/// Every audit path this function writes is a [`sanitized_query_path`] marker
/// whose mode must stay listed in `audit::SANITIZED_QUERY_MODES` — that list is
/// how the readers tell a marker apart from a recorded query.
///
/// Returns up to `top_k` ranked snippets. Errors with `NotImplemented` if the
/// index worker isn't running, or if `mode=vector|hybrid` is requested without
/// an embedding provider.
/// Resolve effective `agent_scope` from an explicit call parameter or
/// `[memory].agent_scope` config.
///
/// Fails closed with `MemoryError::InvalidArgument` on any malformed/unknown
/// scope or when `isolated`/`filter` config lacks a non-empty `MCP_CLIENT_NAME`,
/// so misconfiguration never widens visibility to another agent's memories.
fn resolve_effective_agent_scope(
    svc: &MemoryService,
    agent_scope: Option<&str>,
    client_name: Option<&str>,
) -> Result<Option<String>> {
    if let Some(explicit) = agent_scope {
        return crate::index::store::validate_agent_scope(explicit);
    }

    let config_scope = svc.config.memory.agent_scope.as_str();
    if config_scope.is_empty() || config_scope == "shared" {
        return Ok(None);
    }
    if !matches!(config_scope, "isolated" | "filter") {
        return Err(MemoryError::InvalidArgument(format!(
            "memory.agent_scope={config_scope:?} is not a recognised value \
             (expected \"shared\", \"isolated\", or \"filter\")"
        )));
    }
    let agent_id = client_name
        .filter(|s| !s.trim().is_empty())
        .ok_or_else(|| {
            MemoryError::InvalidArgument(format!(
                "memory.agent_scope={config_scope:?} requires a non-empty MCP_CLIENT_NAME; \
                 refusing unscoped search"
            ))
        })?;
    let formatted = format!("{config_scope}:{agent_id}");
    crate::index::store::validate_agent_scope(&formatted)
}

pub fn memory_search(
    svc: &MemoryService,
    query: &str,
    top_k: usize,
    mode: Option<&str>,
    category: Option<&str>,
    agent_scope: Option<&str>,
) -> Result<Vec<SearchHit>> {
    let client_name = std::env::var("MCP_CLIENT_NAME").ok();
    memory_search_with_client(
        svc,
        query,
        top_k,
        mode,
        category,
        agent_scope,
        client_name.as_deref(),
    )
}

fn memory_search_with_client(
    svc: &MemoryService,
    query: &str,
    top_k: usize,
    mode: Option<&str>,
    category: Option<&str>,
    agent_scope: Option<&str>,
    client_name: Option<&str>,
) -> Result<Vec<SearchHit>> {
    let mode = mode.unwrap_or("bm25");
    let index = match svc.index.as_ref() {
        Some(i) => i,
        None => {
            let err = MemoryError::NotImplemented(
                "index disabled; enable [memory.index].enabled or use mem_grep instead",
            );
            svc.audit_log(AuditEntry::new(TOOL).error(err.to_string()));
            return Err(err);
        }
    };

    index
        .check_search_health()
        .map_err(|e| audit_index_error(svc, mode, query, e))?;

    let effective_scope = resolve_effective_agent_scope(svc, agent_scope, client_name)
        .map_err(|e| audit_index_error(svc, mode, query, e))?;
    let scope_ref = effective_scope.as_deref();

    match mode {
        "bm25" => {
            // Category is filtered in SQL before LIMIT.
            let hits = index
                .search_scoped(query, top_k.max(1), scope_ref, category)
                .map_err(|e| audit_index_error(svc, "bm25", query, e))?;
            index
                .check_search_health()
                .map_err(|e| audit_index_error(svc, mode, query, e))?;
            let tokens = hits
                .iter()
                .map(|h| h.snippet.len() as u64 / 4 + h.path.len() as u64 / 4)
                .sum();
            svc.audit_log(
                AuditEntry::new(TOOL)
                    .path(sanitized_query_path("bm25", query))
                    .bytes(hits.len() as u64)
                    .tokens(tokens),
            );
            Ok(hits)
        }
        "vector" | "hybrid" => {
            // Vector and hybrid paths do not yet apply agent_scope: `files_vec`
            // has no `agent_id` column and `search_vec` is a full-table scan.
            // Rather than silently returning unscoped results (which would
            // break the isolation contract), we degrade to a *scoped* BM25
            // search so the agent never sees another agent's memories. This
            // mirrors the "no embedding provider" fallback below.
            let emb = if scope_ref.is_some() {
                tracing::warn!(
                    "{mode} search requested with agent_scope; vector/hybrid paths do not \
                     yet enforce agent scoping — falling back to scoped BM25 to preserve \
                     the isolation boundary."
                );
                None
            } else {
                svc.embedding.as_ref()
            };
            let emb = match emb {
                Some(e) => e,
                None => {
                    // Graceful fallback: when no embedding provider is
                    // configured (or scope requires BM25), vector/hybrid
                    // silently degrades to BM25 so that callers (auto-recall,
                    // corpus supplement) can safely request hybrid without
                    // checking config first. Uses search_scoped for consistent
                    // agent scope filtering.
                    tracing::debug!(
                        "{mode} requested but no embedding provider — falling back to bm25"
                    );
                    let hits = index
                        .search_scoped(query, top_k.max(1), scope_ref, category)
                        .map_err(|e| {
                            audit_index_error(svc, &fallback_query_mode(mode), query, e)
                        })?;
                    index
                        .check_search_health()
                        .map_err(|e| audit_index_error(svc, mode, query, e))?;
                    svc.audit_log(
                        AuditEntry::new(TOOL)
                            .path(sanitized_query_path(&fallback_query_mode(mode), query))
                            .bytes(hits.len() as u64),
                    );
                    return Ok(hits);
                }
            };

            // Drive the async embedding call from this sync tool handler.
            // We are on a tokio worker thread (the MCP handler is async),
            // so `Handle::block_on` on the *current* runtime would panic
            // ("Cannot start a runtime from within a runtime").
            // `block_in_place` moves this thread out of the scheduler,
            // making a nested `Handle::current().block_on` legal. Requires
            // a multi-thread runtime (the server uses one; tests covering
            // this path must use `#[tokio::test(flavor = "multi_thread")]`).
            // Outside any runtime, fall back to a clean NotImplemented.
            let embedding = tokio::task::block_in_place(|| {
                tokio::runtime::Handle::try_current()
                    .map_err(|_| {
                        MemoryError::NotImplemented(
                            "embedding requires a tokio runtime; tests should use #[tokio::test]",
                        )
                    })?
                    .block_on(emb.embed(query))
            })
            .map_err(|e| {
                svc.audit_log(
                    AuditEntry::new(TOOL)
                        .path(sanitized_query_path("embed", query))
                        .error(e.to_string()),
                );
                MemoryError::Other(format!("embedding failed: {e}"))
            })?;

            let hits = (if mode == "vector" {
                index.search_vec(&embedding.vector, top_k.max(1))
            } else {
                index.search_hybrid(query, &embedding.vector, top_k.max(1))
            })
            .map_err(|e| audit_index_error(svc, mode, query, e))?;
            index
                .check_search_health()
                .map_err(|e| audit_index_error(svc, mode, query, e))?;
            let hits = filter_by_category(hits, category);
            let tokens = hits
                .iter()
                .map(|h| h.snippet.len() as u64 / 4 + h.path.len() as u64 / 4)
                .sum();

            svc.audit_log(
                AuditEntry::new(TOOL)
                    .path(sanitized_query_path(mode, query))
                    .bytes(hits.len() as u64)
                    .tokens(tokens),
            );
            Ok(hits)
        }
        unknown => Err(MemoryError::InvalidArgument(format!(
            "unknown search mode '{unknown}'; expected bm25, vector, or hybrid"
        ))),
    }
}

/// Filter search hits by category, based on the path prefix.
/// Facts are stored under facts/<category>/<ulid>.md.
///
/// Only the vector/hybrid paths use this now: `search_vec` scores a full-table
/// scan in Rust and `search_hybrid` fuses two such lists, so neither has a SQL
/// `WHERE` to push the filter into yet. Both truncate to `top_k` before this
/// runs, so a `category` filter can still come back short — or empty — when
/// other categories own the window: the same truncation defect the bm25 paths
/// now avoid by filtering in SQL. Closing it here means plumbing `category`
/// into `search_vec` / `search_hybrid_inner`.
fn filter_by_category(
    hits: Vec<crate::index::SearchHit>,
    category: Option<&str>,
) -> Vec<crate::index::SearchHit> {
    let Some(cat) = category else { return hits };
    hits.into_iter()
        .filter(|h| {
            // Path like "facts/lesson/ulid.md" → category is the second component.
            h.path.split('/').nth(1) == Some(cat)
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn indexed_service(dir: &std::path::Path, agent_scope: &str) -> MemoryService {
        let mut config = crate::config::AppConfig::default();
        config.global.user_id = "tester".into();
        config.memory.paths.base_dir = dir.to_string_lossy().to_string();
        config.memory.session.base_dir = dir.join("sessions").to_string_lossy().to_string();
        config.memory.mount.strategy = crate::mount::MountStrategyKind::Userland;
        config.memory.git.enabled = false;
        config.memory.index.enabled = true;
        config.memory.agent_scope = agent_scope.to_string();
        MemoryService::new(config).unwrap()
    }

    #[test]
    fn malformed_agent_scope_param_fails_closed_instead_of_widening() {
        let tmp = tempfile::tempdir().unwrap();
        let svc = indexed_service(tmp.path(), "shared");
        let written = svc
            .write("notes/beta.md", "alpha-free beta note zqxbeta", true)
            .unwrap();
        svc.index
            .as_ref()
            .unwrap()
            .reindex_file(
                "notes/beta.md",
                "alpha-free beta note zqxbeta",
                1_700_000_000_000,
                written,
                Some("beta"),
            )
            .unwrap();

        // Control: isolated:alpha sees nothing.
        let control = memory_search_with_client(
            &svc,
            "zqxbeta",
            5,
            Some("bm25"),
            None,
            Some("isolated:alpha"),
            Some("alpha"),
        )
        .unwrap();
        assert!(control.is_empty());

        // Malformed / unknown scope values must fail closed on every mode.
        for bad in [
            "",
            "isolated",
            "isolated:",
            "filter",
            "filter:",
            "unknown",
            "unknown:alpha",
        ] {
            for mode in ["bm25", "vector", "hybrid"] {
                let err = memory_search_with_client(
                    &svc,
                    "zqxbeta",
                    5,
                    Some(mode),
                    None,
                    Some(bad),
                    Some("alpha"),
                )
                .unwrap_err();
                assert!(
                    matches!(err, MemoryError::InvalidArgument(_)),
                    "expected InvalidArgument for mode={mode}, scope={bad:?}, got {err:?}"
                );
            }
        }
    }

    #[test]
    fn config_isolated_or_invalid_scope_fails_closed_without_identity() {
        let tmp = tempfile::tempdir().unwrap();
        let svc = indexed_service(tmp.path(), "isolated");
        let written = svc
            .write("notes/beta.md", "beta secret zqxbeta", true)
            .unwrap();
        svc.index
            .as_ref()
            .unwrap()
            .reindex_file(
                "notes/beta.md",
                "beta secret zqxbeta",
                1_700_000_000_000,
                written,
                Some("beta"),
            )
            .unwrap();

        for missing_id in [None, Some(""), Some("   ")] {
            let err =
                memory_search_with_client(&svc, "zqxbeta", 5, Some("bm25"), None, None, missing_id)
                    .unwrap_err();
            assert!(
                matches!(err, MemoryError::InvalidArgument(_)),
                "expected InvalidArgument for missing client={missing_id:?}, got {err:?}"
            );
        }

        // Valid identity enforces isolation.
        let hits =
            memory_search_with_client(&svc, "zqxbeta", 5, Some("bm25"), None, None, Some("alpha"))
                .unwrap();
        assert!(hits.is_empty());

        // Unknown configured agent_scope also fails closed.
        let svc_bad = indexed_service(tmp.path(), "strict");
        let err = memory_search_with_client(
            &svc_bad,
            "zqxbeta",
            5,
            Some("bm25"),
            None,
            None,
            Some("alpha"),
        )
        .unwrap_err();
        assert!(matches!(err, MemoryError::InvalidArgument(_)));
    }
}
