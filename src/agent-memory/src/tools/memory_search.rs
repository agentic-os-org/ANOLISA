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
/// An explicit `agent_scope` must be `shared`, `isolated:<id>` or `filter:<id>`.
/// Omission uses the configured scope. A disabled index still reports
/// `NotImplemented`. Without embeddings, vector and hybrid fall back to BM25.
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

    // Only validated modes may prefix audit paths, including on scope or health errors.
    let mode = match mode.unwrap_or("bm25") {
        mode @ ("bm25" | "vector" | "hybrid") => mode,
        unknown => {
            return Err(MemoryError::InvalidArgument(format!(
                "unknown search mode '{unknown}'; expected bm25, vector, or hybrid"
            )));
        }
    };

    // Determine and validate effective agent scope before touching the index:
    // neither an explicit override nor a configured `[memory].agent_scope` may
    // silently widen the visibility domain to unscoped search.
    let config_scope_owned;
    let scope_ref = if let Some(scope) = agent_scope {
        crate::index::store::validate_agent_scope(scope)
            .map_err(|e| audit_index_error(svc, mode, query, e))?;
        Some(scope)
    } else {
        let config_scope = svc.config.memory.agent_scope.as_str();
        if config_scope.is_empty() || config_scope == "shared" {
            None
        } else if !matches!(config_scope, "isolated" | "filter") {
            let err = MemoryError::InvalidArgument(format!(
                "[memory].agent_scope={config_scope:?} is not a recognised value \
                 (expected \"shared\", \"isolated\", or \"filter\"); \
                 refusing unscoped search"
            ));
            return Err(audit_index_error(svc, mode, query, err));
        } else if let Some(agent_id) = client_name.filter(|s| !s.trim().is_empty()) {
            config_scope_owned = format!("{config_scope}:{agent_id}");
            crate::index::store::validate_agent_scope(&config_scope_owned)
                .map_err(|e| audit_index_error(svc, mode, query, e))?;
            Some(config_scope_owned.as_str())
        } else {
            let err = MemoryError::InvalidArgument(format!(
                "[memory].agent_scope={config_scope:?} requires a non-empty MCP_CLIENT_NAME; \
                 refusing unscoped search"
            ));
            return Err(audit_index_error(svc, mode, query, err));
        }
    };

    index
        .check_search_health()
        .map_err(|e| audit_index_error(svc, mode, query, e))?;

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
        _ => {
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
    use crate::config::AppConfig;
    use std::path::Path;

    fn indexed_service_in(base: &Path, agent_scope: &str) -> MemoryService {
        let mut config = AppConfig::default();
        config.memory.paths.base_dir = base.to_string_lossy().to_string();
        config.memory.session.base_dir = base.join("sessions").to_string_lossy().to_string();
        config.memory.mount.strategy = crate::mount::MountStrategyKind::Userland;
        config.memory.index.enabled = true;
        config.memory.git.enabled = false;
        config.memory.consolidation.enabled = false;
        config.memory.agent_scope = agent_scope.to_string();
        MemoryService::new(config).unwrap()
    }

    fn write_and_index(svc: &MemoryService, path: &str, content: &str, agent_id: Option<&str>) {
        svc.write(path, content, true).unwrap();
        let index = svc.index.as_ref().expect("index enabled");
        index
            .reindex_file(path, content, 1, content.len() as u64, agent_id)
            .unwrap();
    }

    #[test]
    fn configured_isolated_scope_fails_closed_when_client_name_missing_or_blank() {
        let tmp = tempfile::tempdir().unwrap();
        let svc = indexed_service_in(tmp.path(), "isolated");
        write_and_index(
            &svc,
            "notes/alpha.md",
            "alpha secret codename zephyr",
            Some("alpha"),
        );
        write_and_index(
            &svc,
            "notes/beta.md",
            "beta secret codename quasar",
            Some("beta"),
        );

        for bad_client in [None, Some(""), Some("   ")] {
            let err =
                memory_search_with_client(&svc, "quasar", 5, Some("bm25"), None, None, bad_client)
                    .unwrap_err();
            assert!(
                matches!(err, MemoryError::InvalidArgument(ref msg) if msg.contains("MCP_CLIENT_NAME")),
                "expected InvalidArgument for client={bad_client:?}, got {err:?}"
            );
        }

        // Control: valid client name hides beta's note and still returns alpha's own note.
        let beta_hits =
            memory_search_with_client(&svc, "quasar", 5, Some("bm25"), None, None, Some("alpha"))
                .unwrap();
        assert!(
            beta_hits.is_empty(),
            "isolated alpha must not see beta: {beta_hits:?}"
        );
        let own_hits =
            memory_search_with_client(&svc, "zephyr", 5, Some("bm25"), None, None, Some("alpha"))
                .unwrap();
        assert_eq!(own_hits.len(), 1, "isolated alpha must see own note");
        assert_eq!(own_hits[0].path, "notes/alpha.md");

        // Positive control for unscoped modes: shared and empty scope return both agents' notes.
        for unscoped in ["shared", ""] {
            let tmp_u = tempfile::tempdir().unwrap();
            let svc_u = indexed_service_in(tmp_u.path(), unscoped);
            write_and_index(
                &svc_u,
                "notes/alpha.md",
                "common sharedtoken alpha",
                Some("alpha"),
            );
            write_and_index(
                &svc_u,
                "notes/beta.md",
                "common sharedtoken beta",
                Some("beta"),
            );
            let hits = memory_search_with_client(
                &svc_u,
                "sharedtoken",
                10,
                Some("bm25"),
                None,
                None,
                None,
            )
            .unwrap();
            assert_eq!(
                hits.len(),
                2,
                "unscoped agent_scope={unscoped:?} should return both notes: {hits:?}"
            );
        }
    }

    #[test]
    fn configured_malformed_agent_scope_fails_closed_even_if_mutated_post_init() {
        let tmp = tempfile::tempdir().unwrap();
        let mut svc = indexed_service_in(tmp.path(), "shared");
        write_and_index(
            &svc,
            "notes/beta.md",
            "beta secret codename quasar",
            Some("beta"),
        );

        for bad_scope in ["isolated:alpha", "Isolated", "strict"] {
            svc.config.memory.agent_scope = bad_scope.to_string();
            let err = memory_search_with_client(
                &svc,
                "quasar",
                5,
                Some("bm25"),
                None,
                None,
                Some("alpha"),
            )
            .unwrap_err();
            assert!(
                matches!(err, MemoryError::InvalidArgument(ref msg) if msg.contains("agent_scope")),
                "expected InvalidArgument for scope={bad_scope:?}, got {err:?}"
            );
        }
    }
}
