use std::io::Read;
use std::os::fd::AsFd;
use std::path::Path;

use crate::audit::{AuditEntry, fallback_query_mode, sanitized_query_path};
use crate::error::{MemoryError, Result};
use crate::index::SearchHit;
use crate::service::MemoryService;

const TOOL: &str = "memory_search";

/// Annotate retained hits exactly once from the current on-disk body.
///
/// Index search paths intentionally leave `suspicious` unset so detection is
/// not repeated for every candidate row before `top_k` truncation. The tool
/// boundary applies it only to returned hits and reads up to the indexable
/// file size limit, so every indexed body is inspected in full. This keeps
/// the annotation independent of `max_read_bytes` and consistent with
/// `memory_get_context`; truncating at `max_read_bytes` could miss payloads
/// sitting past the first MiB of an otherwise indexable file.
fn annotate_suspicious_from_disk(svc: &MemoryService, hits: &mut [SearchHit]) {
    let cap = crate::index::extractor::MAX_INDEXABLE_BYTES;
    for hit in hits {
        if hit.suspicious {
            continue;
        }
        let Ok(file) = crate::safe_fs::open_read(svc.mount.root_fd.as_fd(), Path::new(&hit.path))
        else {
            // Fail open: `suspicious` is advisory and must not hide the hit,
            // but make an unreadable indexed row observable.
            tracing::warn!(path = %hit.path, "memory_search could not open hit for suspicious annotation");
            continue;
        };
        let mut body = Vec::new();
        if let Err(error) = file.take(cap).read_to_end(&mut body) {
            tracing::warn!(path = %hit.path, %error, "memory_search could not read hit for suspicious annotation");
            continue;
        }
        let text = String::from_utf8_lossy(&body);
        hit.suspicious = crate::safety::looks_like_prompt_injection(&text);
    }
}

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
    if let Some(scope) = agent_scope {
        crate::index::store::validate_agent_scope(scope)
            .map_err(|e| audit_index_error(svc, mode, query, e))?;
    }
    index
        .check_search_health()
        .map_err(|e| audit_index_error(svc, mode, query, e))?;

    // Determine effective agent scope from parameter or config.
    // We never silently widen the visibility domain: an explicitly configured
    // `isolated`/`filter` scope with no `MCP_CLIENT_NAME` is a misconfiguration,
    // so we warn and run the search *unscoped* (shared semantics) rather than
    // erroring on every request — the operator-facing warn surfaces the
    // misconfiguration, while still letting the agent read its shared memory.
    let config_scope_owned;
    let scope_ref = if let Some(s) = agent_scope {
        Some(s)
    } else {
        let config_scope = &svc.config.memory.agent_scope;
        if config_scope.is_empty() || config_scope == "shared" {
            None
        } else if !matches!(config_scope.as_str(), "isolated" | "filter") {
            tracing::warn!(
                "memory.agent_scope={config_scope:?} is not a recognised value \
                 (expected \"shared\", \"isolated\", or \"filter\"); \
                 falling back to shared (unscoped) search."
            );
            None
        } else if let Ok(agent_id) = std::env::var("MCP_CLIENT_NAME") {
            config_scope_owned = format!("{config_scope}:{agent_id}");
            Some(config_scope_owned.as_str())
        } else {
            tracing::warn!(
                "memory.agent_scope={config_scope:?} requires MCP_CLIENT_NAME but it is unset; \
                 falling back to shared (unscoped) search. Set MCP_CLIENT_NAME or switch \
                 agent_scope to \"shared\" to silence this warning."
            );
            None
        }
    };

    match mode {
        "bm25" => {
            // Category is filtered in SQL before LIMIT.
            let mut hits = index
                .search_scoped(query, top_k.max(1), scope_ref, category)
                .map_err(|e| audit_index_error(svc, "bm25", query, e))?;
            annotate_suspicious_from_disk(svc, &mut hits);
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
                    let mut hits = index
                        .search_scoped(query, top_k.max(1), scope_ref, category)
                        .map_err(|e| {
                            audit_index_error(svc, &fallback_query_mode(mode), query, e)
                        })?;
                    annotate_suspicious_from_disk(svc, &mut hits);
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
            let mut hits = filter_by_category(hits, category);
            annotate_suspicious_from_disk(svc, &mut hits);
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
