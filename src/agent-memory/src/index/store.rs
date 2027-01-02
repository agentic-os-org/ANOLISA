use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use chrono::Utc;
use rusqlite::{Connection, params};

use crate::error::{MemoryError, Result};

use super::SearchHit;

/// SQLite FTS5 BM25 backend used by IndexWorker. All access goes through
/// the inner Connection — guarded by an external Mutex in IndexHandle,
/// which is why mutating methods take `&mut self` (the MutexGuard
/// already provides exclusive access; we use it to drive `transaction`).
pub struct BM25Store {
    conn: Connection,
    /// Time decay lambda for recency-based ranking. `exp(-lambda * age_days)`.
    /// When 0.0, time decay is disabled (default behavior).
    time_decay_lambda: f64,
    /// Time decay alpha: weight of time factor added to search scores.
    time_decay_alpha: f64,
    /// Whether normal search excludes cold files.
    exclude_cold_on_search: bool,
    /// Mount root — derived from the db path so `supersede()` can safely
    /// update on-disk frontmatter without trusting environment variables.
    mount_root: PathBuf,
}

/// Latest schema version this binary knows how to produce.
/// On open, an older DB is upgraded step-by-step until it reaches this
/// version; a newer DB causes the open to fail so a downgraded binary
/// doesn't silently corrupt rows it doesn't understand.
pub(crate) const SCHEMA_VERSION: i64 = 5;

/// What the index currently records for one path.
///
/// The incremental watcher checks this before reading a body. A matching
/// `(mtime_ms, size)` with an existing vector can avoid another body read and
/// embedding call. Full scans use the same fingerprint to skip an upsert,
/// but read the body first and backfill missing vectors separately.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct IndexStat {
    /// Last modification time in milliseconds, as stored at index time.
    pub mtime_ms: i64,
    /// File size in bytes, as stored at index time.
    pub size: u64,
    /// Whether a dense embedding row already exists for this path.
    pub has_vector: bool,
}

impl BM25Store {
    pub fn open(
        path: &Path,
        time_decay_lambda: f64,
        time_decay_alpha: f64,
        exclude_cold_on_search: bool,
    ) -> Result<Self> {
        let mut conn = Connection::open(path)?;
        // Modest sensible defaults: WAL gives concurrent readers while a
        // writer is committing (today everything is serialised through
        // IndexHandle's Mutex but it costs nothing); busy_timeout shields
        // against external SQLite tools probing the file. NORMAL synchronous
        // is the WAL-recommended setting (full fsync per checkpoint, not
        // per commit).
        conn.pragma_update(None, "journal_mode", "WAL").ok();
        conn.pragma_update(None, "synchronous", "NORMAL").ok();
        conn.busy_timeout(std::time::Duration::from_secs(5))?;

        // Derive mount_root from db_path: bm25.db lives at
        // <mount_root>/.anolisa/index/bm25.db, so mount_root is three
        // parents up. Fall back to cwd — the disk frontmatter update
        // is best-effort.
        let mount_root = path
            .parent() // index/
            .and_then(|p| p.parent()) // .anolisa/
            .and_then(|p| p.parent()) // <mount_root>
            .map(|p| p.to_path_buf())
            .unwrap_or_default();

        Self::ensure_schema(&mut conn)?;
        Ok(Self {
            conn,
            time_decay_lambda,
            time_decay_alpha,
            exclude_cold_on_search,
            mount_root,
        })
    }

    #[cfg(test)]
    pub fn open_in_memory() -> Result<Self> {
        Self::open_in_memory_with(0.01, 0.3, true)
    }

    #[cfg(test)]
    pub fn open_in_memory_with(
        time_decay_lambda: f64,
        time_decay_alpha: f64,
        exclude_cold: bool,
    ) -> Result<Self> {
        let mut conn = Connection::open_in_memory()?;
        Self::ensure_schema(&mut conn)?;
        Ok(Self {
            conn,
            time_decay_lambda,
            time_decay_alpha,
            exclude_cold_on_search: exclude_cold,
            mount_root: PathBuf::new(),
        })
    }

    #[cfg(test)]
    fn open_for_test(path: &Path) -> Result<Self> {
        Self::open(path, 0.01, 0.3, true)
    }

    /// Ensure the open connection's schema is at SCHEMA_VERSION.
    /// - Fresh DB (version 0) → apply the v1 baseline.
    /// - Older DB → step through `migrate_<N>_to_<N+1>` until current.
    /// - Newer DB → fail loudly (refuse to operate on unknown schema).
    fn ensure_schema(conn: &mut Connection) -> Result<()> {
        let current: i64 = conn.query_row("PRAGMA user_version", [], |r| r.get(0))?;
        if current > SCHEMA_VERSION {
            return Err(MemoryError::Other(format!(
                "index db schema is at v{current}, binary only supports up to v{SCHEMA_VERSION}; \
                 downgrade is not safe"
            )));
        }
        if current == SCHEMA_VERSION {
            return Ok(());
        }

        // Claim the SQLite writer before choosing each migration. Another
        // process can finish an upgrade while we wait for this lock; using
        // the earlier version would repeat ALTER TABLE and disable its index.
        // Keep each schema step and its version update in one transaction.
        loop {
            let tx = conn.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
            let at: i64 = tx.query_row("PRAGMA user_version", [], |r| r.get(0))?;
            match at {
                SCHEMA_VERSION => return Ok(()),
                n if n > SCHEMA_VERSION => {
                    return Err(MemoryError::Other(format!(
                        "index db schema is at v{n}, binary only supports up to v{SCHEMA_VERSION}; \
                         downgrade is not safe"
                    )));
                }
                0 => Self::migrate_0_to_1(&tx)?,
                1 => Self::migrate_1_to_2(&tx)?,
                2 => Self::migrate_2_to_3(&tx)?,
                3 => Self::migrate_3_to_4(&tx)?,
                4 => Self::migrate_4_to_5(&tx)?,
                // Future steps insert here, each bumping `at`.
                n => {
                    return Err(MemoryError::Other(format!(
                        "no migration registered from schema v{n} to v{}",
                        n + 1
                    )));
                }
            }
            tx.pragma_update(None, "user_version", at + 1)?;
            tx.commit()?;
        }
    }

    /// Initial schema (v1): file metadata table + FTS5 BM25 over body.
    fn migrate_0_to_1(tx: &rusqlite::Transaction<'_>) -> Result<()> {
        tx.execute_batch(
            r#"
            CREATE TABLE IF NOT EXISTS files (
                rowid       INTEGER PRIMARY KEY,
                path        TEXT NOT NULL UNIQUE,
                mtime_ms    INTEGER NOT NULL,
                size        INTEGER NOT NULL,
                indexed_at  TEXT NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(
                path UNINDEXED,
                body,
                tokenize='trigram'
            );
            "#,
        )?;
        Ok(())
    }

    /// Schema v2: add `files_vec` for dense embeddings alongside FTS5.
    fn migrate_1_to_2(tx: &rusqlite::Transaction<'_>) -> Result<()> {
        tx.execute_batch(
            r#"
            CREATE TABLE IF NOT EXISTS files_vec (
                path TEXT PRIMARY KEY,
                embedding BLOB NOT NULL
            );
            "#,
        )?;
        Ok(())
    }

    /// Schema v3: add cold tracking columns to `files`.
    fn migrate_2_to_3(tx: &rusqlite::Transaction<'_>) -> Result<()> {
        tx.execute_batch(
            r#"
            ALTER TABLE files ADD COLUMN access_count INTEGER DEFAULT 0;
            ALTER TABLE files ADD COLUMN last_accessed_ms INTEGER DEFAULT 0;
            ALTER TABLE files ADD COLUMN is_cold INTEGER DEFAULT 0;
            "#,
        )?;
        Ok(())
    }

    /// Schema v4: add `is_superseded` for conflict resolution.
    fn migrate_3_to_4(tx: &rusqlite::Transaction<'_>) -> Result<()> {
        tx.execute(
            "ALTER TABLE files ADD COLUMN is_superseded INTEGER DEFAULT 0",
            [],
        )?;
        Ok(())
    }

    /// Schema v5: add agent_id column for per-agent memory scoping.
    fn migrate_4_to_5(tx: &rusqlite::Transaction<'_>) -> Result<()> {
        tx.execute(
            "ALTER TABLE files ADD COLUMN agent_id TEXT DEFAULT NULL",
            [],
        )?;
        Ok(())
    }

    /// Restores can preserve both metadata fields even when the body changes.
    pub(super) fn matches_scan_entry(
        &self,
        rel_path: &str,
        mtime_ms: i64,
        size: u64,
        body: &str,
    ) -> Result<bool> {
        Ok(self.conn.query_row(
            "SELECT EXISTS (
                SELECT 1 FROM files_fts
                WHERE rowid = (SELECT rowid FROM files
                               WHERE path = ?1 AND mtime_ms = ?2 AND size = ?3)
                  AND body = ?4
             )",
            params![rel_path, mtime_ms, size, body],
            |row| row.get(0),
        )?)
    }

    /// Insert or replace a file's index entry. `body` is the extracted
    /// text. All writes happen inside one transaction so a crash mid-
    /// upsert can't leave `files` and `files_fts` out of sync.
    pub fn upsert(
        &mut self,
        rel_path: &str,
        mtime_ms: i64,
        size: u64,
        body: &str,
        agent_id: Option<&str>,
    ) -> Result<()> {
        let now = Utc::now().to_rfc3339();
        // Acquire the writer before reading; a deferred read-to-write upgrade
        // can fail immediately with SQLITE_BUSY instead of using busy_timeout.
        let tx = self
            .conn
            .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let existing_rowid: Option<i64> = tx
            .query_row(
                "SELECT rowid FROM files WHERE path = ?1",
                params![rel_path],
                |r| r.get(0),
            )
            .ok();

        match existing_rowid {
            Some(rowid) => {
                // A vector describes the extracted body, so metadata-only
                // refreshes keep it while changed content needs backfilling.
                tx.execute(
                    "DELETE FROM files_vec WHERE path = ?1 AND EXISTS (
                        SELECT 1 FROM files_fts WHERE rowid = ?2 AND body <> ?3
                     )",
                    params![rel_path, rowid, body],
                )?;
                tx.execute(
                    "UPDATE files SET mtime_ms=?1, size=?2, indexed_at=?3, agent_id=COALESCE(agent_id, ?4) WHERE rowid=?5",
                    params![mtime_ms, size as i64, now, agent_id, rowid],
                )?;
                tx.execute("DELETE FROM files_fts WHERE rowid = ?1", params![rowid])?;
                tx.execute(
                    "INSERT INTO files_fts(rowid, path, body) VALUES (?1, ?2, ?3)",
                    params![rowid, rel_path, body],
                )?;
            }
            None => {
                tx.execute(
                    "INSERT INTO files (path, mtime_ms, size, indexed_at, agent_id) \
                     VALUES (?1, ?2, ?3, ?4, ?5)",
                    params![rel_path, mtime_ms, size as i64, now, agent_id],
                )?;
                let rowid = tx.last_insert_rowid();
                tx.execute(
                    "INSERT INTO files_fts(rowid, path, body) VALUES (?1, ?2, ?3)",
                    params![rowid, rel_path, body],
                )?;
            }
        }
        tx.commit()?;
        Ok(())
    }

    /// Remove one file's metadata, text, and vector without matching descendants.
    /// Unlike `remove`, exact matching cannot evict wildcard- or case-alike
    /// neighbors. Use for known regular files; returns whether any row existed.
    pub(super) fn remove_file(&mut self, rel_path: &str) -> Result<bool> {
        let tx = self.conn.transaction()?;
        tx.execute(
            "DELETE FROM files_fts WHERE rowid IN (SELECT rowid FROM files WHERE path = ?1)",
            params![rel_path],
        )?;
        let files = tx.execute("DELETE FROM files WHERE path = ?1", params![rel_path])?;
        let vectors = tx.execute("DELETE FROM files_vec WHERE path = ?1", params![rel_path])?;
        tx.commit()?;
        Ok(files > 0 || vectors > 0)
    }

    /// Remove a file's index entry. Returns true if any row existed.
    ///
    /// Cascade semantics: if `rel_path` matches a stored row exactly, that
    /// row is removed. Additionally, any descendant whose path starts with
    /// `rel_path + "/"` is removed too — this matters when a *directory* is
    /// renamed or moved out of the tree, in which case notify may not emit
    /// per-file unlinks for every leaf. Without the cascade those rows
    /// would linger as stale FTS hits forever.
    ///
    /// Wraps everything in one transaction so `files` and `files_fts` stay
    /// consistent on partial failure.
    pub fn remove(&mut self, rel_path: &str) -> Result<bool> {
        let tx = self.conn.transaction()?;
        let prefix = format!("{rel_path}/");
        let rowids: Vec<i64> = {
            let mut stmt =
                tx.prepare("SELECT rowid FROM files WHERE path = ?1 OR instr(path, ?2) = 1")?;
            let rows = stmt.query_map(params![rel_path, prefix], |r| r.get::<_, i64>(0))?;
            rows.flatten().collect()
        };
        let existed = !rowids.is_empty();
        for rid in rowids {
            tx.execute("DELETE FROM files_fts WHERE rowid = ?1", params![rid])?;
            tx.execute("DELETE FROM files WHERE rowid = ?1", params![rid])?;
        }
        // Cascade: remove corresponding vector embeddings.
        tx.execute(
            "DELETE FROM files_vec WHERE path = ?1 OR instr(path, ?2) = 1",
            params![rel_path, prefix],
        )?;
        tx.commit()?;
        Ok(existed)
    }

    pub fn search(&self, query: &str, top_k: usize, exclude_cold: bool) -> Result<Vec<SearchHit>> {
        self.search_scoped(query, top_k, exclude_cold, None, None)
    }

    /// Search with an optional, case-sensitive agent scope.
    /// - `None` or `Some("shared")` searches all agents.
    /// - `isolated:<id>` matches only that exact agent ID.
    /// - `filter:<id>` also includes untagged rows (SQL NULL).
    ///
    /// An empty ID matches an empty client name. An empty scope, an unknown
    /// spelling or an ID containing quotes, semicolons, path separators or
    /// control characters returns `InvalidArgument`.
    ///
    /// `category` restricts results to one fact category and is applied **in
    /// SQL, before `LIMIT`**, on every bm25 path — the MATCH query, its
    /// OR-quoted retry and the short-CJK LIKE fallback. Facts live under
    /// `facts/<category>/<ulid>.md`, so the filter is a path-prefix `GLOB`
    /// (case-sensitive; see `category_glob_pattern`). Filtering in Rust
    /// *after* the limit instead would return zero hits whenever another
    /// category filled the unfiltered top-k window, which is exactly what bm25
    /// term-frequency/length normalization produces.
    pub fn search_scoped(
        &self,
        query: &str,
        top_k: usize,
        exclude_cold: bool,
        agent_scope: Option<&str>,
        category: Option<&str>,
    ) -> Result<Vec<SearchHit>> {
        let scope = resolve_agent_scope(agent_scope)?;
        if query.trim().is_empty() {
            return Err(MemoryError::InvalidArgument("empty search query".into()));
        }
        let fts_q = sanitize_fts_query(query);
        if fts_q.is_empty() {
            return Ok(Vec::new());
        }

        let cold_filter = if exclude_cold {
            "AND f.is_cold = 0"
        } else {
            ""
        };
        let superseded_filter = "AND f.is_superseded = 0";

        if top_k == 0 {
            return Ok(Vec::new());
        }

        // The FTS5 `trigram` tokenizer emits one token per 3-character
        // window. A query term shorter than 3 chars (common for CJK words
        // like "花名" / "小云") produces zero tokens and MATCH silently
        // returns nothing. When any term is that short we fall back to a
        // `body LIKE '%term%'` substring scan — trigram can't help here,
        // but a linear scan over the (small) indexed corpus still recalls
        // the right rows. Long-token-only queries keep the BM25 path.
        let tokens: Vec<&str> = fts_q.split_whitespace().collect();
        let needs_like_fallback = tokens.iter().any(|t| t.chars().count() < 3);
        if needs_like_fallback {
            return self.search_like(
                &tokens,
                top_k,
                cold_filter,
                superseded_filter,
                &scope,
                category,
            );
        }

        // ── BM25 / FTS5 MATCH path (all terms ≥ 3 chars) ──────────────
        let match_query = literal_fts_query(&tokens, " ");
        // Agent scope filter: when set, only return results from the specified agent.
        // Use parameterised binding (`?3`) rather than `format!()` so an
        // attacker-controlled `MCP_CLIENT_NAME` cannot escape the literal.
        // `/` and `\` are rejected so a client name like `org/team/agent`
        // cannot be confused with a path component elsewhere in the query.
        let (agent_filter, agent_param) = agent_scope_sql_match(&scope);
        // The MATCH query numbers its parameters, so the category slot is `?3`
        // only when the agent filter did not already take it.
        let category_slot = if agent_param.is_some() { "?4" } else { "?3" };
        let (category_filter, category_param) = category_filter_sql(category, category_slot);

        // Only a constant time boost preserves the FTS5 ordering. Otherwise
        // stream all eligible matches without sorting by the wrong score.
        let rerank = self.time_decay_alpha != 0.0 && self.time_decay_lambda != 0.0;
        let (order, limit) = if rerank {
            ("", usize::MAX)
        } else {
            ("ORDER BY rank, f.path", top_k)
        };
        let sql = format!(
            r#"
            SELECT f.path,
                   snippet(files_fts, 1, '«', '»', '…', 16) AS snip,
                   bm25(files_fts) AS rank,
                   f.mtime_ms
            FROM files_fts
            JOIN files f ON f.rowid = files_fts.rowid
            WHERE files_fts MATCH ?1 {cold_filter} {superseded_filter} {agent_filter}
                  {category_filter}
            {order}
            LIMIT ?2
        "#
        );
        let mut stmt = self.conn.prepare(&sql)?;
        let now_ms = Utc::now().timestamp_millis();
        let best_first = |a: &SearchHit, b: &SearchHit| {
            b.score
                .total_cmp(&a.score)
                .then_with(|| a.path.cmp(&b.path))
        };
        let mut search = |query: &str| -> Result<Vec<SearchHit>> {
            let bind = match_bind(query, limit, &agent_param, &category_param);
            let mut rows = stmt.query(rusqlite::params_from_iter(bind.iter()))?;
            let mut hits = Vec::new();
            while let Some(row) = rows.next()? {
                // FTS5 ranks stronger matches more negatively. SearchHit scores
                // are higher-is-better, including the additive recency boost.
                let relevance = -row.get::<_, f64>(2)?;
                let decay = time_decay_at(row.get(3)?, self.time_decay_lambda, now_ms);
                hits.push(SearchHit {
                    path: row.get(0)?,
                    snippet: row.get(1)?,
                    score: relevance + self.time_decay_alpha * decay,
                    suspicious: false,
                });
                // Bound retained candidates just as in vector search.
                if hits.len() == top_k.saturating_mul(2) {
                    hits.select_nth_unstable_by(top_k, best_first);
                    hits.truncate(top_k);
                }
            }
            Ok(hits)
        };

        let mut hits = search(&match_query)?;
        // Fall back to partial matches only when no row matches all terms.
        if hits.is_empty() && tokens.len() > 1 {
            hits = search(&literal_fts_query(&tokens, " OR "))?;
        }
        if rerank {
            hits.sort_unstable_by(best_first);
            hits.truncate(top_k);
        }
        for hit in &mut hits {
            hit.suspicious =
                crate::safety::looks_like_prompt_injection(&strip_snippet_markers(&hit.snippet));
        }
        Ok(hits)
    }

    /// LIKE-based substring fallback for queries that the trigram tokenizer
    /// cannot serve (any term < 3 chars, e.g. short CJK words). AND-joins
    /// one `body LIKE ? ESCAPE '\'` clause per token so multi-term queries
    /// keep "all terms must appear" semantics; when the AND query returns
    /// zero rows and there are multiple tokens, retries with OR-joined
    /// clauses so partial matches still surface (mirroring the BM25 path's
    /// OR fallback). `_` and `%` surviving `sanitize_fts_query` are
    /// backslash-escaped so they match literally. Scoring is a coarse
    /// term-frequency sum plus time decay — no BM25 is available off the
    /// MATCH path, but recall (not ranking) is the goal. `category` is applied
    /// here too, so the LIKE fallback filters before Rust scoring and before
    /// the OR retry's pool `LIMIT`.
    fn search_like(
        &self,
        tokens: &[&str],
        top_k: usize,
        cold_filter: &str,
        superseded_filter: &str,
        scope: &AgentScope<'_>,
        category: Option<&str>,
    ) -> Result<Vec<SearchHit>> {
        if tokens.is_empty() {
            return Ok(Vec::new());
        }
        let (agent_filter, agent_param) = agent_scope_sql_like(scope);
        let (category_filter, category_param) = category_filter_sql(category, "?");
        // Read the clock once per scan so a slow full AND scan cannot make a
        // newer row look older merely because its turn came later.
        let now_ms = Utc::now().timestamp_millis();

        let run_query =
            |joiner: &str, pool: usize, rank_matches: bool| -> Result<Vec<(String, String, i64)>> {
                let like_clause = tokens
                    .iter()
                    .map(|_| "files_fts.body LIKE ? ESCAPE '\\'")
                    .collect::<Vec<_>>()
                    .join(joiner);

                // OR-joined queries match a superset of rows, so the pool cap
                // would otherwise truncate arbitrarily (SQLite returns rows in
                // unspecified order without ORDER BY) and could drop a strong
                // multi-token match past the LIMIT. Rank by matched-token
                // count (LIKE evaluates to 0/1 in SQLite) so LIMIT keeps the
                // strongest rows; exact frequency scoring still happens in
                // Rust below. The AND path skips this: every row already
                // matches all tokens, so the count is a constant.
                let order_clause = if rank_matches {
                    let match_sum = tokens
                        .iter()
                        .map(|_| "(files_fts.body LIKE ? ESCAPE '\\')")
                        .collect::<Vec<_>>()
                        .join(" + ");
                    format!("ORDER BY ({match_sum}) DESC")
                } else {
                    // No SQL ORDER BY or LIMIT on the AND path: the LIKE path
                    // has no rank, and ordering or limiting by arbitrary row
                    // order would discard high-frequency old documents before
                    // Rust scoring sees them.
                    String::new()
                };
                // The AND path must hand every match to Rust so term frequency
                // can rank the full candidate set before `top_k` truncation.
                // Only the ranked OR retry keeps a SQL-side pool bound.
                let limit_clause = if rank_matches { "LIMIT ?" } else { "" };

                // Parenthesise the LIKE clause so OR-joined terms don't bind
                // looser than the trailing AND filters.
                let sql = format!(
                    r#"
                SELECT f.path, files_fts.body, f.mtime_ms
                FROM files_fts
                JOIN files f ON f.rowid = files_fts.rowid
                WHERE ({like_clause}) {cold_filter} {superseded_filter} {agent_filter}
                      {category_filter}
                {order_clause}
                {limit_clause}
                "#
                );

                let like_patterns: Vec<String> = tokens.iter().map(|t| like_pattern(t)).collect();
                let mut bind: Vec<rusqlite::types::Value> = like_patterns
                    .iter()
                    .map(|s| rusqlite::types::Value::Text(s.clone()))
                    .collect();
                if let Some(ref agent_id) = agent_param {
                    bind.push(rusqlite::types::Value::Text(agent_id.clone()));
                }
                if let Some(ref pattern) = category_param {
                    bind.push(rusqlite::types::Value::Text(pattern.clone()));
                }
                // ORDER BY comes after WHERE in the SQL text, so its pattern
                // params bind after the WHERE + agent + category params.
                if rank_matches {
                    for s in &like_patterns {
                        bind.push(rusqlite::types::Value::Text(s.clone()));
                    }
                    bind.push(rusqlite::types::Value::Integer(sqlite_limit(pool.max(1))));
                }

                let mut stmt = self.conn.prepare(&sql)?;
                let rows = stmt.query_map(rusqlite::params_from_iter(bind.iter()), |row| {
                    Ok((
                        row.get::<_, String>(0)?,
                        row.get::<_, String>(1)?,
                        row.get::<_, i64>(2)?,
                    ))
                })?;
                Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?)
            };

        let pool_size = top_k.saturating_mul(4);
        let rows = run_query(" AND ", pool_size, false)?;
        // OR fallback mirroring the BM25 MATCH path: AND semantics return
        // zero rows when any single token is absent from the corpus, which
        // is routine for auto-recall keyword queries carrying filler tokens
        // (e.g. "um"). Retry with OR so partial matches surface; SQL-side
        // ranking keeps the strongest rows within the pool and the
        // frequency scoring below decides the final order. Pool widened to
        // at least 50 rows (the `detect_conflicts_like` precedent) so the
        // Rust scorer sees a broad candidate set.
        let rows = if rows.is_empty() && tokens.len() > 1 {
            run_query(" OR ", pool_size.max(50), true)?
        } else {
            rows
        };

        let mut out: Vec<SearchHit> = Vec::new();
        for (path, body, mtime_ms) in rows {
            // Anchor the snippet on the shortest query token that actually
            // occurs in this body. OR-fallback rows may lack the globally
            // shortest token, which would degrade the snippet to the first
            // 24 chars of the body — useless to the auto-recall adapter,
            // which injects only the snippet. Matching is ASCII
            // case-insensitive to mirror SQLite LIKE, and the needle is the
            // body-cased occurrence so `make_snippet` can anchor on it.
            let needle = tokens
                .iter()
                .filter_map(|t| ascii_ci_find(&body, t).map(|pos| &body[pos..pos + t.len()]))
                .min_by_key(|m| m.chars().count())
                .unwrap_or("");
            let snippet = make_snippet(&body, needle, 24);
            let suspicious =
                crate::safety::looks_like_prompt_injection(&strip_snippet_markers(&snippet));
            // Case-insensitive frequency: SQLite LIKE is ASCII
            // case-insensitive by default, so a case-sensitive `matches()`
            // would under-count (to zero) for mixed-case ASCII matches,
            // collapsing the score to pure time decay. CJK is unaffected
            // (LIKE is case-sensitive for non-ASCII).
            let body_lower = body.to_lowercase();
            let freq: f64 = tokens
                .iter()
                .map(|t| body_lower.matches(&t.to_lowercase()).count() as f64)
                .sum();
            let decay = time_decay_at(mtime_ms, self.time_decay_lambda, now_ms);
            out.push(SearchHit {
                path,
                snippet,
                score: freq + self.time_decay_alpha * decay,
                suspicious,
            });
        }
        out.sort_by(|a, b| b.score.total_cmp(&a.score));
        out.truncate(top_k);
        Ok(out)
    }

    /// Deep search: include cold files too.
    pub fn search_deep(&self, query: &str, top_k: usize) -> Result<Vec<SearchHit>> {
        self.search(query, top_k, false)
    }

    /// Compact the index: mark old, never-accessed files as cold and
    /// remove them from the FTS index. Returns the number of files compacted.
    ///
    /// Cold criteria: `access_count == 0 AND age > cold_after_days`.
    /// Files with `access_count > 0` are never compacted (warm protection).
    ///
    /// `cold_after_days` is an unbounded `u64` read straight from config, so
    /// the day span is widened with checked arithmetic. A threshold too large
    /// to express as a millisecond offset pins the cutoff at `i64::MIN`, which
    /// reads as "nothing is old enough to go cold" -- not even a row stamped
    /// with the minimum representable `mtime_ms` -- rather than overflowing
    /// the multiply (a panic in debug builds) or wrapping it into a future
    /// cutoff that cools the whole warm set (release builds).
    pub fn compact(&mut self, cold_after_days: u64) -> Result<usize> {
        let now_ms: i64 = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_millis() as i64)
            .unwrap_or(0);
        // The unrepresentable-threshold cutoff has to be `i64::MIN` itself,
        // not the widest representable span subtracted from `now_ms`: with a
        // positive clock, `now_ms - i64::MAX` lands above `i64::MIN`, so a row
        // stored at the minimum timestamp would still be cold enough.
        let cutoff_ms = i64::try_from(cold_after_days)
            .ok()
            .and_then(|days| days.checked_mul(86_400_000))
            .map_or(i64::MIN, |span_ms| now_ms.saturating_sub(span_ms));

        let tx = self.conn.transaction()?;

        // Find files eligible for cold marking.
        let cold_paths: Vec<String> = {
            let mut stmt = tx.prepare(
                "SELECT path FROM files WHERE access_count = 0 \
                 AND mtime_ms < ?1 AND is_cold = 0",
            )?;
            let rows = stmt.query_map(params![cutoff_ms], |r| r.get::<_, String>(0))?;
            rows.collect::<std::result::Result<Vec<_>, _>>()?
        };

        // A failed update must roll back earlier cold marks, otherwise the
        // caller sees success and an inflated count after a partial compaction.
        {
            let mut stmt = tx.prepare("UPDATE files SET is_cold = 1 WHERE path = ?1")?;
            for path in &cold_paths {
                stmt.execute(params![path])?;
            }
        }

        tx.commit()?;
        Ok(cold_paths.len())
    }

    /// Return counts of warm vs cold files.
    pub fn warm_cold_counts(&self) -> Result<(usize, usize)> {
        let warm: i64 =
            self.conn
                .query_row("SELECT COUNT(*) FROM files WHERE is_cold = 0", [], |r| {
                    r.get(0)
                })?;
        let cold: i64 =
            self.conn
                .query_row("SELECT COUNT(*) FROM files WHERE is_cold = 1", [], |r| {
                    r.get(0)
                })?;
        Ok((warm as usize, cold as usize))
    }

    /// Detect potential conflicts: search for files similar to the given
    /// text and return those with BM25 score above the threshold.
    pub fn detect_conflicts(&self, text: &str, threshold: f64) -> Result<Vec<(String, f64)>> {
        if text.trim().is_empty() {
            return Ok(Vec::new());
        }
        let fts_q = sanitize_fts_query(text);
        if fts_q.is_empty() {
            return Ok(Vec::new());
        }

        // Same short-CJK gap as `search_scoped`: a trigram query term < 3
        // chars produces zero tokens and MATCH silently returns nothing,
        // so duplicates/contradictions with short-CJK keywords would slip
        // past conflict detection. Fall back to a LIKE substring scan.
        let tokens: Vec<&str> = fts_q.split_whitespace().collect();
        if tokens.iter().any(|t| t.chars().count() < 3) {
            return self.detect_conflicts_like(&tokens, threshold);
        }
        let match_query = literal_fts_query(&tokens, " ");

        // Search excluding cold and superseded files.
        let sql = r#"
            SELECT f.path, bm25(files_fts) AS rank
            FROM files_fts
            JOIN files f ON f.rowid = files_fts.rowid
            WHERE files_fts MATCH ?1 AND f.is_cold = 0 AND f.is_superseded = 0
            ORDER BY rank
            LIMIT 5
        "#;
        let mut stmt = self.conn.prepare(sql)?;
        let rows = stmt.query_map(params![match_query], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, f64>(1)?))
        })?;

        let results: Vec<(String, f64)> = rows
            .collect::<rusqlite::Result<Vec<_>>>()?
            .into_iter()
            .filter(|(_, score)| *score >= threshold)
            .collect();

        Ok(results)
    }

    /// LIKE-based conflict detection fallback for short-CJK queries (any term
    /// < 3 chars). No BM25 is available off the MATCH path, so the score is a
    /// term-frequency sum plus time decay — always ≥ 0, hence ≥ the
    /// typically-negative BM25 `threshold`. This is deliberately
    /// recall-oriented: when we can't rank, flag every substring match as a
    /// potential conflict rather than silently miss a duplicate/contradiction.
    /// A row decode failure aborts detection; the caller logs it and writes
    /// without superseding. Successful results are still reviewed first.
    fn detect_conflicts_like(&self, tokens: &[&str], threshold: f64) -> Result<Vec<(String, f64)>> {
        if tokens.is_empty() {
            return Ok(Vec::new());
        }
        let like_clause = tokens
            .iter()
            .map(|_| "files_fts.body LIKE ? ESCAPE '\\'")
            .collect::<Vec<_>>()
            .join(" AND ");
        // No ORDER BY: the MATCH path orders by BM25 rank, but the LIKE path
        // has no rank, and ordering by mtime would cut high-frequency old
        // documents before scoring. Fetch a generous pool, score in Rust,
        // then sort + truncate.
        let sql = format!(
            r#"
            SELECT f.path, files_fts.body, f.mtime_ms
            FROM files_fts
            JOIN files f ON f.rowid = files_fts.rowid
            WHERE {like_clause} AND f.is_cold = 0 AND f.is_superseded = 0
            LIMIT 50
            "#
        );
        let like_patterns: Vec<String> = tokens.iter().map(|t| like_pattern(t)).collect();
        let bind: Vec<rusqlite::types::Value> = like_patterns
            .iter()
            .map(|s| rusqlite::types::Value::Text(s.clone()))
            .collect();
        let mut stmt = self.conn.prepare(&sql)?;
        let rows = stmt.query_map(rusqlite::params_from_iter(bind.iter()), |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, i64>(2)?,
            ))
        })?;

        let mut out: Vec<(String, f64)> = Vec::new();
        for row in rows {
            let (path, body, mtime_ms) = row?;
            // Case-insensitive frequency: SQLite LIKE is ASCII
            // case-insensitive, so a Rust `matches()` (case-sensitive) would
            // under-count and zero the score for mixed-case matches.
            let body_lower = body.to_lowercase();
            let freq: f64 = tokens
                .iter()
                .map(|t| body_lower.matches(&t.to_lowercase()).count() as f64)
                .sum();
            let decay = time_decay(mtime_ms, self.time_decay_lambda);
            let score = freq + self.time_decay_alpha * decay;
            if score >= threshold {
                out.push((path, score));
            }
        }
        // Highest score first, then cap at 5 to match the MATCH path's LIMIT.
        out.sort_by(|a, b| b.1.total_cmp(&a.1));
        out.truncate(5);
        Ok(out)
    }

    /// Mark a file as superseded by another file. The superseded file
    /// remains on disk but is excluded from normal search.
    pub fn supersede(&mut self, old_path: &str, new_id: &str) -> Result<()> {
        // Update the database flag.
        self.conn.execute(
            "UPDATE files SET is_superseded = 1 WHERE path = ?1",
            params![old_path],
        )?;

        // Update the frontmatter in the file on disk.
        // This is best-effort — the DB flag is the authoritative source.
        // mount_root is derived from the db path (not an env var), and we
        // canonicalize before checking containment to guard against path
        // traversal via `..` segments.
        if !self.mount_root.as_os_str().is_empty() {
            let file_path = self.mount_root.join(old_path);
            // Resolve symlinks and `..` before checking containment.
            let canonical = file_path.canonicalize().unwrap_or(file_path.clone());
            if canonical.starts_with(&self.mount_root) && canonical.is_file() {
                let _ = add_superseded_frontmatter(&canonical, new_id);
            }
        }

        Ok(())
    }

    /// Store a dense embedding vector for `rel_path`. The vector is
    /// serialised as a little-endian f32 BLOB.
    pub fn upsert_vec(&mut self, rel_path: &str, embedding: &[f32]) -> Result<()> {
        let blob: Vec<u8> = embedding.iter().flat_map(|f| f.to_le_bytes()).collect();
        self.conn.execute(
            "INSERT OR REPLACE INTO files_vec (path, embedding) VALUES (?1, ?2)",
            params![rel_path, blob],
        )?;
        Ok(())
    }

    /// Vector-only search: returns `(path, cosine_similarity)` ordered
    /// by descending similarity with time decay boost.
    ///
    /// Superseded rows and, when `exclude_cold_on_search` is set, cold rows
    /// are filtered before ranking so they never consume the `top_k` budget.
    /// Vector rows without a matching `files` entry remain eligible.
    pub fn search_vec(&self, query_vec: &[f32], top_k: usize) -> Result<Vec<(String, f64)>> {
        let now_ms = Utc::now().timestamp_millis();
        self.search_vec_with_cold(query_vec, top_k, self.exclude_cold_on_search, now_ms)
    }

    // Keep this override private: vector searches use the store default,
    // while hybrid searches pass their per-call cold policy. Superseded and
    // optionally cold rows are filtered before ranking; standalone vectors stay eligible.
    fn search_vec_with_cold(
        &self,
        query_vec: &[f32],
        top_k: usize,
        exclude_cold: bool,
        now_ms: i64,
    ) -> Result<Vec<(String, f64)>> {
        let q_norm = l2_normalise(query_vec);

        // JOIN with files to get mtime in a single query (avoids N+1).
        // exclude_cold binds as 0/1; 0 disables the cold predicate, keeping SQL static.
        let mut stmt = self.conn.prepare(
            "SELECT v.path, v.embedding, f.mtime_ms \
             FROM files_vec v LEFT JOIN files f ON f.path = v.path \
             WHERE COALESCE(f.is_superseded, 0) = 0 \
               AND (?1 = 0 OR COALESCE(f.is_cold, 0) = 0)",
        )?;
        let rows = stmt.query_map(params![exclude_cold], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, Vec<u8>>(1)?,
                row.get::<_, Option<i64>>(2)?,
            ))
        })?;

        // Partitioning can reorder tied scores. Record their original scan
        // positions and use them as the last ranking key.
        let best_first = |a: &(usize, String, f64), b: &(usize, String, f64)| {
            b.2.total_cmp(&a.2).then_with(|| a.0.cmp(&b.0))
        };
        let mut scores = Vec::new();
        let mut cutoff = None;
        for (position, row) in rows.enumerate() {
            let (path, blob, mtime_opt) = row?;
            let stored = blob_to_f32(&blob);
            if stored.len() != q_norm.len() {
                continue;
            }
            let similarity = dot_product(&q_norm, &stored) as f64;
            // Filter non-finite scores (from zero-norm or degenerate embeddings).
            if !similarity.is_finite() {
                tracing::debug!("skipping non-finite similarity for {path}: {similarity}");
                continue;
            }
            let decay = time_decay_at(mtime_opt.unwrap_or(0), self.time_decay_lambda, now_ms);
            let adjusted = similarity * (1.0 + self.time_decay_alpha * decay);
            // Row decoding must still report errors when top_k is zero.
            if top_k == 0 || cutoff.is_some_and(|score| adjusted.total_cmp(&score).is_le()) {
                continue;
            }
            scores.push((position, path, adjusted));
            if scores.len() == top_k.saturating_mul(2) {
                let (_, last, _) = scores.select_nth_unstable_by(top_k - 1, best_first);
                cutoff = Some(last.2);
                scores.truncate(top_k);
            }
        }

        scores.sort_unstable_by(best_first);
        scores.truncate(top_k);
        Ok(scores
            .into_iter()
            .map(|(_, path, score)| (path, score))
            .collect())
    }

    /// Hybrid search: combines BM25 keyword ranking with vector cosine
    /// similarity using reciprocal rank fusion (RRF, k=60).
    ///
    /// This method is the one callers should use when both the index and
    /// an embedding provider are available.
    pub fn search_hybrid(
        &self,
        query: &str,
        query_vec: &[f32],
        top_k: usize,
    ) -> Result<Vec<SearchHit>> {
        self.search_hybrid_with_cold(query, query_vec, top_k, self.exclude_cold_on_search)
    }

    /// Hybrid search with explicit cold control.
    pub fn search_hybrid_with_cold(
        &self,
        query: &str,
        query_vec: &[f32],
        top_k: usize,
        exclude_cold: bool,
    ) -> Result<Vec<SearchHit>> {
        // Use one reference time for the vector scan and rank fusion.
        let now_ms = Utc::now().timestamp_millis();
        self.search_hybrid_inner(query, query_vec, top_k, exclude_cold, now_ms)
    }

    fn search_hybrid_inner(
        &self,
        query: &str,
        query_vec: &[f32],
        top_k: usize,
        exclude_cold: bool,
        now_ms: i64,
    ) -> Result<Vec<SearchHit>> {
        // A row decode failure makes a fallback result untrustworthy, even
        // when the other strategy succeeds with no matches.
        let candidate_limit = top_k.saturating_mul(2);
        let bm25_hits = match self.search(query, candidate_limit, exclude_cold) {
            Err(e) if is_row_decode_error(&e) => {
                tracing::error!(
                    "hybrid search: BM25 row decode failed (tables=files/files_fts, db={}): {e}; {ROW_DECODE_RECOVERY}",
                    self.conn.path().unwrap_or(":memory:")
                );
                return Err(e);
            }
            result => result,
        };
        let vec_hits = self.search_vec_with_cold(query_vec, candidate_limit, exclude_cold, now_ms);
        let vec_hits = match vec_hits {
            Err(e) if is_row_decode_error(&e) => {
                tracing::error!(
                    "hybrid search: vector row decode failed (table=files_vec, db={}): {e}; {ROW_DECODE_RECOVERY}",
                    self.conn.path().unwrap_or(":memory:")
                );
                return Err(e);
            }
            result => result,
        };

        let (bm25_hits, vec_hits): (Vec<SearchHit>, Vec<(String, f64)>) =
            match (bm25_hits, vec_hits) {
                (Ok(b), Ok(v)) => (b, v),
                (Err(e), Ok(v)) => {
                    tracing::warn!("hybrid search: BM25 failed ({e}); falling back to vector-only");
                    (Vec::new(), v)
                }
                (Ok(b), Err(e)) => {
                    tracing::warn!("hybrid search: vector failed ({e}); falling back to BM25-only");
                    (b, Vec::new())
                }
                (Err(bm25_err), Err(vec_err)) => {
                    tracing::warn!(
                        "hybrid search: both BM25 ({bm25_err}) and vector ({vec_err}) failed"
                    );
                    return Ok(Vec::new());
                }
            };

        if bm25_hits.is_empty() && vec_hits.is_empty() {
            return Ok(Vec::new());
        }
        if vec_hits.is_empty() {
            return Ok(bm25_hits.into_iter().take(top_k).collect());
        }
        if bm25_hits.is_empty() {
            // Reconstruct SearchHit from vector-only results.
            return Ok(vec_hits
                .into_iter()
                .take(top_k)
                .map(|(path, score)| SearchHit {
                    path,
                    snippet: String::new(),
                    score,
                    suspicious: false,
                })
                .collect());
        }

        // RRF: score = Σ 1/(k + rank_i) for each result set.
        const RRF_K: f64 = 60.0;
        let mut rrf: std::collections::HashMap<String, (f64, i64)> =
            std::collections::HashMap::new(); // (rrf_score, mtime_ms)
        let mut snippets: std::collections::HashMap<String, (String, bool)> =
            std::collections::HashMap::new();

        for (rank, hit) in bm25_hits.iter().enumerate() {
            let rrf_score = 1.0 / (RRF_K + (rank as f64 + 1.0));
            let entry = rrf.entry(hit.path.clone()).or_insert((0.0, 0));
            entry.0 += rrf_score;
            if entry.1 == 0 {
                // BM25 hits don't have mtime; look it up.
                entry.1 = self.mtime_for(&hit.path).unwrap_or(0);
            }
            snippets
                .entry(hit.path.clone())
                .or_insert((hit.snippet.clone(), hit.suspicious));
        }
        for (rank, (path, _)) in vec_hits.iter().enumerate() {
            let rrf_score = 1.0 / (RRF_K + (rank as f64 + 1.0));
            let entry = rrf.entry(path.clone()).or_insert((0.0, 0));
            entry.0 += rrf_score;
            if entry.1 == 0 {
                entry.1 = self.mtime_for(path).unwrap_or(0);
            }
        }

        // Apply time decay to each merged result.
        let mut merged: Vec<(String, f64)> = rrf
            .into_iter()
            .map(|(path, (rrf_score, mtime_ms))| {
                let decay = time_decay_at(mtime_ms, self.time_decay_lambda, now_ms);
                let final_score = rrf_score + self.time_decay_alpha * decay;
                (path, final_score)
            })
            .collect();
        // A tied score at the cutoff must not let HashMap iteration pick the winner.
        merged.sort_by(|a, b| b.1.total_cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
        merged.truncate(top_k);

        Ok(merged
            .into_iter()
            .map(|(path, score)| {
                let (snippet, suspicious) = snippets.remove(&path).unwrap_or_default();
                SearchHit {
                    path,
                    snippet,
                    score,
                    suspicious,
                }
            })
            .collect())
    }

    pub fn count(&self) -> Result<usize> {
        let n: i64 = self
            .conn
            .query_row("SELECT COUNT(*) FROM files", [], |r| r.get(0))?;
        Ok(n as usize)
    }

    pub fn known_paths(&self) -> Result<Vec<String>> {
        let mut stmt = self.conn.prepare("SELECT path FROM files")?;
        let rows = stmt.query_map([], |r| r.get::<_, String>(0))?;
        let out: Vec<String> = rows.flatten().collect();
        Ok(out)
    }

    /// Relative paths marked superseded in the index database (authoritative
    /// even when on-disk frontmatter could not be updated or is absent).
    pub fn superseded_paths(&self) -> Result<HashSet<String>> {
        let mut stmt = self
            .conn
            .prepare("SELECT path FROM files WHERE COALESCE(is_superseded, 0) != 0")?;
        let rows = stmt.query_map([], |r| r.get::<_, String>(0))?;
        let out = rows.collect::<rusqlite::Result<HashSet<String>>>()?;
        Ok(out)
    }

    /// Paths present in the `files` (BM25) table that have no matching row
    /// in `files_vec`. Used by full_scan's backfill pass to compute vectors
    /// for files that exist on disk and are BM25-indexed but were never
    /// embedded — e.g. written before an embedding provider was configured,
    /// or recovered after an inotify overflow.
    pub fn paths_without_vec(&self) -> Result<Vec<String>> {
        let mut stmt = self.conn.prepare(
            "SELECT f.path FROM files f \
             LEFT JOIN files_vec v ON v.path = f.path \
             WHERE v.path IS NULL",
        )?;
        let rows = stmt.query_map([], |r| r.get::<_, String>(0))?;
        let out: Vec<String> = rows.flatten().collect();
        Ok(out)
    }

    pub fn mtime_for(&self, rel_path: &str) -> Option<i64> {
        self.conn
            .query_row(
                "SELECT mtime_ms FROM files WHERE path = ?1",
                params![rel_path],
                |r| r.get(0),
            )
            // Treat an unreadable timestamp as unknown so the next startup/overflow
            // full scan reindexes a readable file; no periodic scan runs.
            .ok()
    }

    /// Index metadata used by incremental updates and full scans:
    /// the stored `(mtime_ms, size)` plus whether a vector row exists.
    /// `None` means the path is not indexed at all.
    ///
    /// `size` is stored as `INTEGER`; it is clamped at 0 because a negative
    /// value can only come from a corrupt row and must never compare equal
    /// to a real `u64` file length.
    pub fn index_stat_for(&self, rel_path: &str) -> Option<IndexStat> {
        self.conn
            .query_row(
                "SELECT f.mtime_ms, f.size, v.path IS NOT NULL \
                 FROM files f LEFT JOIN files_vec v ON v.path = f.path \
                 WHERE f.path = ?1",
                params![rel_path],
                |r| {
                    Ok(IndexStat {
                        mtime_ms: r.get(0)?,
                        size: r.get::<_, i64>(1)?.max(0) as u64,
                        has_vector: r.get::<_, i64>(2)? != 0,
                    })
                },
            )
            .ok()
    }
}

pub(crate) const ROW_DECODE_RECOVERY: &str = "a server restart may reindex readable files with corrupt timestamps, but cannot reliably repair corrupt paths or vectors; rebuild the index from source data if the error persists";

// Row conversion failures cannot safely degrade to partial hybrid results.
// IntegralValueOutOfRange is defensive for future narrower integer reads.
pub(crate) fn is_row_decode_error(error: &MemoryError) -> bool {
    matches!(
        error,
        MemoryError::Sqlite(
            rusqlite::Error::FromSqlConversionFailure(..)
                | rusqlite::Error::IntegralValueOutOfRange(..)
                | rusqlite::Error::InvalidColumnType(..)
        )
    )
}

/// Strip FTS5 snippet highlight markers («, », …) so that prompt-injection
/// detection runs against the cleaned text rather than the decorated snippet.
fn strip_snippet_markers(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            '«' | '»' | '…' => {}
            other => out.push(other),
        }
    }
    out
}

// ── agent scope helpers (shared by MATCH and LIKE search paths) ───────

#[derive(Clone, Copy)]
enum ScopeKind {
    /// Only the agent's own memories.
    Isolated,
    /// Agent's own plus unscoped (agent_id IS NULL) memories.
    Filter,
}

type AgentScope<'a> = Option<(ScopeKind, &'a str)>;

/// Validate an explicit override before checking the health of an enabled index.
pub(crate) fn validate_agent_scope(scope: &str) -> Result<()> {
    resolve_agent_scope(Some(scope)).map(|_| ())
}

/// Only omission and the exact spelling `shared` remove the SQL predicate.
fn resolve_agent_scope(agent_scope: Option<&str>) -> Result<AgentScope<'_>> {
    let scope = match agent_scope {
        None | Some("shared") => return Ok(None),
        Some(scope) => scope,
    };
    // Split once and preserve the entire ID. An empty MCP_CLIENT_NAME is
    // indexed as an empty string, distinct from an untagged (NULL) row.
    let (kind, agent_id) = match scope.split_once(':') {
        Some(("isolated", id)) => (ScopeKind::Isolated, id),
        Some(("filter", id)) => (ScopeKind::Filter, id),
        _ => {
            return Err(MemoryError::InvalidArgument(
                "invalid agent_scope, expected shared, isolated:<id> or filter:<id>".into(),
            ));
        }
    };
    if agent_id.contains(|c: char| c.is_control() || matches!(c, '\'' | '"' | ';' | '\\' | '/')) {
        return Err(MemoryError::InvalidArgument(format!(
            "agent_scope contains invalid characters: {agent_id:?}"
        )));
    }
    Ok(Some((kind, agent_id)))
}

/// Agent filter SQL for the FTS5 MATCH path. Uses explicit `?3` because the
/// MATCH query numbers its parameters (`?1` = query, `?2` = limit).
fn agent_scope_sql_match(scope: &AgentScope<'_>) -> (String, Option<String>) {
    match scope {
        None => (String::new(), None),
        Some((ScopeKind::Isolated, id)) => {
            ("AND f.agent_id = ?3".to_string(), Some(id.to_string()))
        }
        Some((ScopeKind::Filter, id)) => (
            "AND (f.agent_id = ?3 OR f.agent_id IS NULL)".to_string(),
            Some(id.to_string()),
        ),
    }
}

/// Agent filter SQL for the LIKE fallback path. Uses bare positional `?`
/// because the LIKE query binds a variable number of leading pattern params,
/// so fixed `?3` numbering would be wrong.
fn agent_scope_sql_like(scope: &AgentScope<'_>) -> (String, Option<String>) {
    match scope {
        None => (String::new(), None),
        Some((ScopeKind::Isolated, id)) => ("AND f.agent_id = ?".to_string(), Some(id.to_string())),
        Some((ScopeKind::Filter, id)) => (
            "AND (f.agent_id = ? OR f.agent_id IS NULL)".to_string(),
            Some(id.to_string()),
        ),
    }
}

/// Build a `LIKE` pattern matching `token` as a substring, backslash-escaping
/// the `%` / `_` / `\` wildcards so they match literally. `sanitize_fts_query`
/// keeps `_` (and drops `%`), but escaping all three is defensive against
/// future sanitisation changes.
fn like_pattern(token: &str) -> String {
    let mut s = String::with_capacity(token.len() + 4);
    s.push('%');
    for c in token.chars() {
        match c {
            '_' | '%' | '\\' => {
                s.push('\\');
                s.push(c);
            }
            other => s.push(other),
        }
    }
    s.push('%');
    s
}

/// Build the `GLOB` pattern that restricts a search to one fact category.
/// Facts are written to `facts/<category>/<ulid>.md` (see
/// `consolidation::writer`), so a prefix pattern is exact.
///
/// `GLOB` and not `LIKE` because SQLite folds ASCII case in `LIKE`
/// (`'facts/Interest/x.md' LIKE 'facts/interest/%'` is true), while category
/// matching has always been a case-sensitive comparison — the Rust-side
/// `filter_by_category` this pushed into SQL used `==` on the second path
/// component. On Linux one store can hold both `facts/interest/` and
/// `facts/Interest/`, and conflating them does more than leak a row: the
/// wrong-case file also spends a `top_k` slot that a requested-category fact
/// should have filled.
///
/// `GLOB` has no `ESCAPE` clause, so its three metacharacters — `*`, `?` and
/// `[` — are neutralised by wrapping each in a single-character bracket class
/// (`[*]`, `[?]`, `[[]`), which `GLOB` reads as a literal. `]` and `^` are
/// literal outside a class and must not be escaped. That leaves a category
/// unable to widen the prefix or swallow the trailing separator, the same
/// guarantee the backslash escaping gave `like_pattern`.
fn category_glob_pattern(category: &str) -> String {
    let mut s = String::with_capacity(category.len() + 8);
    s.push_str("facts/");
    for c in category.chars() {
        match c {
            '*' | '?' | '[' => {
                s.push('[');
                s.push(c);
                s.push(']');
            }
            other => s.push(other),
        }
    }
    s.push_str("/*");
    s
}

/// Category filter SQL plus the pattern to bind for it. `placeholder` is the
/// parameter marker the surrounding query needs: a numbered `?3`/`?4` on the
/// MATCH paths (whose query numbers its parameters), a bare `?` on the LIKE
/// fallback (which binds a variable number of leading pattern params).
fn category_filter_sql(category: Option<&str>, placeholder: &str) -> (String, Option<String>) {
    match category {
        None => (String::new(), None),
        Some(cat) => (
            format!("AND f.path GLOB {placeholder}"),
            Some(category_glob_pattern(cat)),
        ),
    }
}

// SQLite treats a negative LIMIT as unbounded. Never wrap a large usize
// to a negative integer when binding a search window.
fn sqlite_limit(limit: usize) -> i64 {
    i64::try_from(limit).unwrap_or(i64::MAX)
}

/// Bind values for the FTS5 MATCH queries: `?1` = FTS query, `?2` = limit, then
/// the optional agent-scope and category params in the order their `?N` slots
/// were allocated (`category_filter_sql` picks `?3` when there is no agent
/// filter and `?4` when there is one). rusqlite binds positionally, so this
/// stays in step with the SQL text without a branch per combination.
fn match_bind(
    fts_q: &str,
    top_k: usize,
    agent_param: &Option<String>,
    category_param: &Option<String>,
) -> Vec<rusqlite::types::Value> {
    let mut bind = vec![
        rusqlite::types::Value::Text(fts_q.to_string()),
        rusqlite::types::Value::Integer(sqlite_limit(top_k)),
    ];
    for v in [agent_param, category_param].into_iter().flatten() {
        bind.push(rusqlite::types::Value::Text(v.clone()));
    }
    bind
}

/// Byte-wise ASCII case-insensitive substring search, mirroring SQLite
/// LIKE semantics (ASCII case-insensitive, exact bytes otherwise).
/// Returned offsets are always char boundaries: a valid UTF-8 needle
/// never starts or ends with a continuation byte, and ASCII case
/// folding never maps to or from non-ASCII bytes, so a byte-level
/// match cannot begin or end mid-character.
fn ascii_ci_find(haystack: &str, needle: &str) -> Option<usize> {
    let h = haystack.as_bytes();
    let n = needle.as_bytes();
    if n.is_empty() || n.len() > h.len() {
        return None;
    }
    h.windows(n.len()).position(|w| w.eq_ignore_ascii_case(n))
}

/// Produce a snippet window of `radius` chars on each side of the first
/// occurrence of `needle` in `body`, wrapped in `«»` and elided with `…` so
/// it is shaped like the FTS5 `snippet()` output the MATCH path returns.
/// Falls back to the first `radius` chars of the body if `needle` is absent.
fn make_snippet(body: &str, needle: &str, radius: usize) -> String {
    if needle.is_empty() {
        return body.chars().take(radius).collect();
    }
    let npos = match body.find(needle) {
        Some(p) => p,
        None => return body.chars().take(radius).collect(),
    };
    let before: Vec<char> = body[..npos].chars().collect();
    let needle_chars: Vec<char> = needle.chars().collect();
    let after_start = (npos + needle.len()).min(body.len());
    let after: Vec<char> = body[after_start..].chars().collect();

    let start = before.len().saturating_sub(radius);
    let end = radius.min(after.len());

    let mut s = String::new();
    if start > 0 {
        s.push('…');
    }
    s.extend(before[start..].iter());
    s.push('«');
    s.extend(needle_chars.iter());
    s.push('»');
    s.extend(after[..end].iter());
    if end < after.len() {
        s.push('…');
    }
    s
}

/// Normalize raw query terms, retaining dots in filenames and version numbers.
/// The returned terms must be quoted before use in an FTS5 MATCH expression.
/// `-` is dropped because FTS5 interprets a leading `-` as the NOT
/// operator, so naïvely keeping it would silently invert match intent
/// (`hello-world` → match docs containing "hello" but NOT "world").
fn sanitize_fts_query(q: &str) -> String {
    q.split_whitespace()
        .map(|t| {
            t.chars()
                .filter(|c| c.is_alphanumeric() || matches!(c, '_' | '.'))
                .collect::<String>()
        })
        .filter(|t| !t.is_empty())
        .collect::<Vec<_>>()
        .join(" ")
}

/// Encode sanitized terms as FTS5 literals; SQL binding does not quote MATCH syntax.
/// A space separator requires all terms; ` OR ` allows any term to match.
/// Quote escaping is defensive: the current sanitizer already removes quotes.
fn literal_fts_query(tokens: &[&str], separator: &str) -> String {
    tokens
        .iter()
        .map(|token| format!("\"{}\"", token.replace('"', "\"\"")))
        .collect::<Vec<_>>()
        .join(separator)
}

pub(crate) fn mtime_ms_of(meta: &std::fs::Metadata) -> i64 {
    let dur = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok());
    match dur {
        Some(d) => d.as_millis() as i64,
        None => SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis() as i64)
            .unwrap_or(0),
    }
}

// ── vector helpers ─────────────────────────────────────────────

/// Compute exponential time decay: `exp(-lambda * age_days)`.
/// Returns 1.0 for very recent files, approaching 0 for old files.
/// When `lambda` is 0, always returns 1.0 (no decay).
pub(crate) fn time_decay(mtime_ms: i64, lambda: f64) -> f64 {
    time_decay_at(mtime_ms, lambda, Utc::now().timestamp_millis())
}

fn time_decay_at(mtime_ms: i64, lambda: f64, now_ms: i64) -> f64 {
    if lambda == 0.0 {
        return 1.0;
    }
    let age_days = now_ms.saturating_sub(mtime_ms).max(0) as f64 / 86_400_000.0;
    (-lambda * age_days).exp()
}

fn l2_normalise(vec: &[f32]) -> Vec<f32> {
    let norm: f32 = vec.iter().map(|x| x * x).sum::<f32>().sqrt();
    if norm == 0.0 {
        return vec.to_vec();
    }
    vec.iter().map(|x| x / norm).collect()
}

fn dot_product(a: &[f32], b: &[f32]) -> f32 {
    a.iter().zip(b).map(|(x, y)| x * y).sum()
}

fn blob_to_f32(blob: &[u8]) -> Vec<f32> {
    blob.chunks_exact(4)
        .map(|chunk| f32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]))
        .collect()
}

/// Add `superseded_by` to the frontmatter of an existing markdown file.
///
/// The frontmatter opening fence is only recognized at byte 0: indexed files
/// are not guaranteed to carry frontmatter (`mem_write` stores raw content),
/// and a `---` separator inside the body must never be mistaken for a fence —
/// splicing the marker there would corrupt the note.
///
/// Superseding a note still requires an LF opening fence. The CRLF
/// support in the task reader and task export does not apply to notes.
fn add_superseded_frontmatter(path: &std::path::Path, new_id: &str) -> std::io::Result<()> {
    let content = std::fs::read_to_string(path)?;
    // Files without a leading frontmatter fence are left untouched: the
    // DB flag is the authoritative supersession marker (see `supersede`).
    let Some(rest) = content.strip_prefix("---\n") else {
        return Ok(());
    };
    // Locate the closing fence so the marker lands inside the frontmatter.
    // A `superseded_by:` mention in the body does not count — only the
    // frontmatter block can hold the authoritative on-disk marker.
    let Some(fence_rel) = rest.find("\n---") else {
        return Ok(()); // unclosed frontmatter — nothing to anchor to
    };
    // Empty frontmatter ("---\n---\nbody") is also skipped: `rest` then
    // starts with the closing fence, so `rest.find("\n---")` finds nothing
    // and the file stays untouched — the right call, since every reader
    // fails to see frontmatter there and a marker would never be read
    // back.
    let frontmatter = &rest[..fence_rel];
    if frontmatter.contains("superseded_by:") {
        return Ok(()); // Already superseded.
    }
    // The id must not carry line breaks: a `\n` would terminate the
    // frontmatter block and let a future caller inject arbitrary keys.
    // The only production caller passes a 26-char ULID; this pins the
    // contract without assuming the length.
    debug_assert!(!new_id.contains('\n') && !new_id.contains('\r'));
    // Insert as the last frontmatter key, right before the closing fence.
    let insert_point = 4 + fence_rel + 1;
    let new_content = format!(
        "{}superseded_by: {}\n{}",
        &content[..insert_point],
        new_id,
        &content[insert_point..]
    );
    std::fs::write(path, new_content)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn remove_file_reports_only_actual_evictions() {
        let mut store = BM25Store::open_in_memory().unwrap();
        assert!(!store.remove_file("missing.md").unwrap());
        store.upsert("text.md", 0, 4, "text", None).unwrap();
        assert!(store.remove_file("text.md").unwrap());
        assert!(!store.remove_file("text.md").unwrap());

        // Vector cleanup remains unconditional even without file metadata.
        store.upsert_vec("vector.md", &[1.0, 0.0]).unwrap();
        assert!(store.remove_file("vector.md").unwrap());
        assert!(store.search_vec(&[1.0, 0.0], 10).unwrap().is_empty());
        assert!(!store.remove_file("vector.md").unwrap());
    }

    #[test]
    fn literal_search_recalls_dotted_terms() {
        let mut store = BM25Store::open_in_memory().unwrap();
        store
            .upsert(
                "notes/deployment.md",
                100,
                80,
                "Configure config.toml for example.com using release v1.2.3",
                None,
            )
            .unwrap();
        for query in ["config.toml", "example.com", "v1.2.3"] {
            let hits = store.search(query, 10, true).unwrap();
            assert_eq!(hits.len(), 1, "existing memory must match {query:?}");
            assert_eq!(hits[0].path, "notes/deployment.md");
        }
    }

    #[test]
    fn literal_search_keeps_all_terms_before_or_fallback() {
        let mut store = BM25Store::open_in_memory().unwrap();
        for (path, body) in [
            ("both.md", "deployment config.toml"),
            ("word-only.md", "deployment unrelated"),
            ("file-only.md", "config.toml unrelated"),
        ] {
            store
                .upsert(path, 100, body.len() as u64, body, None)
                .unwrap();
        }
        let hits = store.search("deployment config.toml", 10, true).unwrap();
        assert_eq!(
            hits.iter().map(|hit| hit.path.as_str()).collect::<Vec<_>>(),
            vec!["both.md"],
            "a dotted term must not turn an AND search into OR fallback"
        );

        // With no exact conjunction, the existing OR fallback still applies.
        let hits = store.search("absent config.toml", 10, true).unwrap();
        assert_eq!(hits.len(), 2);
        assert!(hits.iter().all(|hit| hit.path != "word-only.md"));
    }

    #[test]
    fn literal_search_treats_boolean_words_as_text() {
        let mut store = BM25Store::open_in_memory().unwrap();
        store
            .upsert("null.md", 100, 30, "constraint NOT NULL", None)
            .unwrap();
        store
            .upsert("other.md", 100, 20, "constraint required", None)
            .unwrap();

        for query in ["NOT", "constraint NOT NULL"] {
            let hits = store.search(query, 10, true).unwrap();
            assert_eq!(
                hits.iter().map(|hit| hit.path.as_str()).collect::<Vec<_>>(),
                vec!["null.md"],
                "natural-language query must retain {query:?} literally"
            );
        }

        store.upsert("gate.md", 100, 10, "AND gate", None).unwrap();
        let hits = store.search("AND", 10, true).unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].path, "gate.md");
    }

    #[test]
    fn literal_search_preserves_scope_and_short_term_fallback() {
        let mut store = BM25Store::open_in_memory().unwrap();
        for (path, agent) in [("alpha.md", "alpha"), ("beta.md", "beta")] {
            store
                .upsert(path, 100, 30, "花名 config.toml", Some(agent))
                .unwrap();
        }
        for query in ["config.toml", "花名 config.toml"] {
            let hits = store
                .search_scoped(query, 10, true, Some("isolated:alpha"), None)
                .unwrap();
            assert_eq!(hits.len(), 1, "scoped query {query:?}");
            assert_eq!(hits[0].path, "alpha.md");
        }
    }

    #[test]
    fn literal_search_combines_category_and_agent_filters_before_limit() {
        let mut store = BM25Store::open_in_memory().unwrap();
        for (path, agent) in [
            ("facts/config/alpha.md", "alpha"),
            ("facts/config/beta.md", "beta"),
            ("facts/other/alpha.md", "alpha"),
        ] {
            store
                .upsert(path, 100, 30, "config.toml NOT NULL", Some(agent))
                .unwrap();
        }
        for query in ["config.toml", "NOT", "absent config.toml"] {
            let hits = store
                .search_scoped(query, 1, true, Some("isolated:alpha"), Some("config"))
                .unwrap();
            assert_eq!(hits.len(), 1, "combined filters for {query:?}");
            assert_eq!(hits[0].path, "facts/config/alpha.md");
        }
    }

    #[test]
    fn literal_search_conflicts_accept_dots_and_boolean_words() {
        let mut store = BM25Store::open_in_memory().unwrap();
        store
            .upsert("fact.md", 100, 40, "config.toml requires NOT NULL", None)
            .unwrap();
        for query in ["config.toml", "NOT", "config.toml requires NOT NULL"] {
            let conflicts = store.detect_conflicts(query, -2.0).unwrap();
            assert_eq!(conflicts.len(), 1, "conflict query {query:?}");
            assert_eq!(conflicts[0].0, "fact.md");
        }
    }

    #[test]
    fn upsert_search_remove_roundtrip() {
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("notes/a.md", 100, 10, "rust loves ownership", None)
            .unwrap();
        s.upsert("notes/b.md", 100, 10, "python uses gc", None)
            .unwrap();

        let hits = s.search("rust", 5, true).unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].path, "notes/a.md");

        s.remove("notes/a.md").unwrap();
        let hits = s.search("rust", 5, true).unwrap();
        assert!(hits.is_empty());
    }

    #[test]
    fn search_reports_row_decode_errors_in_match_and_or_paths() {
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("good.md", 100, 10, "deploymentmarker", Some("alpha"))
            .unwrap();
        s.upsert("bad.md", 100, 10, "deploymentmarker", Some("alpha"))
            .unwrap();
        // Fault injection in a private SQLite index; normal writes use i64 timestamps.
        s.conn
            .execute(
                "UPDATE files SET mtime_ms = 'invalid' WHERE path = 'bad.md'",
                [],
            )
            .unwrap();

        for scope in [None, Some("isolated:alpha")] {
            for query in ["deploymentmarker", "deploymentmarker absentterm"] {
                assert!(matches!(
                    s.search_scoped(query, 5, true, scope, None),
                    Err(MemoryError::Sqlite(rusqlite::Error::InvalidColumnType(
                        _,
                        _,
                        _
                    )))
                ));
            }
        }
        assert!(s.search("nomatchingterm", 5, true).unwrap().is_empty());
    }

    #[test]
    fn search_like_reports_row_decode_errors_in_and_or_paths() {
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("bad.md", 100, 10, "花名登记为小云", None).unwrap();
        s.conn
            .execute("UPDATE files SET mtime_ms = 'invalid'", [])
            .unwrap();

        for query in ["花名", "花名 zz"] {
            assert!(matches!(
                s.search(query, 5, true),
                Err(ref e) if is_row_decode_error(e)
            ));
        }
    }

    #[test]
    fn conflict_search_reports_row_decode_errors_in_match_and_like_paths() {
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("bad.md", 100, 10, "deploymentmarker 花名登记", None)
            .unwrap();
        s.conn
            .execute("UPDATE files SET path = X'00' WHERE path = 'bad.md'", [])
            .unwrap();

        for query in ["deploymentmarker", "花名"] {
            assert!(matches!(
                s.detect_conflicts(query, -2.0),
                Err(ref e) if is_row_decode_error(e)
            ));
        }
    }

    #[test]
    fn hybrid_reports_bm25_row_decode_error() {
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("bad.md", 100, 10, "deploymentmarker", None)
            .unwrap();
        s.conn
            .execute("UPDATE files SET mtime_ms = 'invalid'", [])
            .unwrap();

        assert!(
            s.search_hybrid("nomatchingterm", &[1.0, 0.0], 5)
                .unwrap()
                .is_empty()
        );
        assert!(matches!(
            s.search_hybrid("deploymentmarker", &[1.0, 0.0], 5),
            Err(ref e) if is_row_decode_error(e)
        ));
    }

    #[test]
    fn vector_limits_preserve_the_stable_score_prefix() {
        let mut s = BM25Store::open_in_memory_with(0.0, 0.0, true).unwrap();
        let query = [1.0, 0.0];
        // Reverse lexical order within each score, including ties across batches.
        for i in (0..41).rev() {
            let score = (i % 5) as f32 / 2.0 - 1.0;
            s.upsert_vec(&format!("{i:02}.md"), &[score, 0.0]).unwrap();
        }
        s.upsert_vec("wrong-size.md", &[2.0]).unwrap();
        s.upsert_vec("nonfinite.md", &[f32::NAN, 0.0]).unwrap();

        let all = s.search_vec(&query, usize::MAX).unwrap();
        assert_eq!(all.len(), 41);
        assert_eq!(all[0], ("39.md".to_string(), 1.0));
        assert_eq!(all[1], ("34.md".to_string(), 1.0));
        for k in 0..=all.len() + 1 {
            assert_eq!(
                s.search_vec(&query, k).unwrap(),
                all[..k.min(all.len())],
                "top_k = {k}"
            );
        }
    }

    #[test]
    fn vector_cutoff_uses_the_adjusted_score() {
        let mut s = BM25Store::open_in_memory_with(1.0, 1.0, true).unwrap();
        s.upsert_vec("first.md", &[1.0]).unwrap();
        s.upsert_vec("second.md", &[0.5]).unwrap();

        // The later row beats the cutoff only after the recency boost.
        s.upsert("recent.md", i64::MAX, 4, "text", None).unwrap();
        s.upsert_vec("recent.md", &[0.75]).unwrap();
        assert_eq!(
            s.search_vec(&[1.0], 1).unwrap(),
            vec![("recent.md".to_string(), 1.5)]
        );
    }

    #[test]
    fn vector_cutoff_uses_one_reference_time() {
        let mut store = BM25Store::open_in_memory_with(1.0, 1.0, true).unwrap();
        let now_ms = 86_400_000;
        // At k=1 the first two rows establish a cutoff. The last row has
        // the same similarity but is newer by exactly one millisecond.
        for (path, mtime) in [("b.md", 0), ("a.md", 0), ("c.md", 1)] {
            store.upsert(path, mtime, 4, "text", None).unwrap();
            store.upsert_vec(path, &[1.0]).unwrap();
        }
        let hits = store.search_vec_with_cold(&[1.0], 3, true, now_ms).unwrap();
        assert_eq!(hits[0].0, "c.md");
        assert!(hits[0].1 > hits[1].1);
        assert_eq!(hits[1], ("b.md".to_string(), 1.0 + (-1.0_f64).exp()));
        assert_eq!(hits[2].1, hits[1].1);
        let first = store.search_vec_with_cold(&[1.0], 1, true, now_ms).unwrap();
        assert_eq!(first, hits[..1]);
        let fallback = store
            .search_hybrid_inner("absent", &[1.0], 1, true, now_ms)
            .unwrap();
        assert_eq!(fallback[0].path, hits[0].0);
        assert_eq!(fallback[0].score, hits[0].1);
    }

    #[test]
    fn hybrid_tied_ranks_share_one_recency_boost() {
        let mut store = BM25Store::open_in_memory_with(1.0, 1.0, false).unwrap();
        store.upsert("z.md", 100, 6, "marker", None).unwrap();
        store.upsert("a.md", 100, 5, "other", None).unwrap();
        store.upsert_vec("a.md", &[1.0]).unwrap();

        // Each file ranks first in one list. Only the path breaks the tie.
        let hits = store
            .search_hybrid_inner("marker", &[1.0], 2, false, 86_400_100)
            .unwrap();
        assert_eq!(hits[0].path, "a.md");
        assert_eq!(hits[1].path, "z.md");
        assert_eq!(hits[0].score, 1.0 / 61.0 + (-1.0_f64).exp());
        assert_eq!(hits[0].score, hits[1].score);
    }

    #[test]
    fn vector_and_hybrid_report_vector_row_decode_error() {
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("known.md", 100, 10, "deploymentmarker", None)
            .unwrap();
        s.upsert_vec("known.md", &[1.0, 0.0]).unwrap();
        // Keep BM25 intact while making the vector row's path unreadable as text.
        s.conn
            .execute(
                "UPDATE files_vec SET path = X'00' WHERE path = 'known.md'",
                [],
            )
            .unwrap();

        for result in [
            s.search_vec(&[1.0, 0.0], 0).map(|_| ()),
            s.search_vec(&[1.0, 0.0], 5).map(|_| ()),
            s.search_hybrid("deploymentmarker", &[1.0, 0.0], 5)
                .map(|_| ()),
        ] {
            assert!(matches!(
                result,
                Err(ref e) if is_row_decode_error(e)
            ));
        }
    }

    #[test]
    fn search_reports_invalid_utf8_as_row_decode_error() {
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("bad.md", 100, 10, "deploymentmarker", None)
            .unwrap();
        s.conn
            .execute("UPDATE files SET path = CAST(X'FF' AS TEXT)", [])
            .unwrap();

        let err = s.search("deploymentmarker", 5, true).unwrap_err();
        assert!(matches!(
            err,
            MemoryError::Sqlite(rusqlite::Error::FromSqlConversionFailure(..))
        ));
        let err = s
            .search_hybrid("deploymentmarker", &[1.0, 0.0], 5)
            .unwrap_err();
        assert!(matches!(
            err,
            MemoryError::Sqlite(rusqlite::Error::FromSqlConversionFailure(..))
        ));
    }

    #[test]
    fn row_decode_error_classification_covers_integer_overflow() {
        let err = MemoryError::Sqlite(rusqlite::Error::IntegralValueOutOfRange(0, i64::MAX));
        assert!(is_row_decode_error(&err));
        assert!(!is_row_decode_error(&MemoryError::Sqlite(
            rusqlite::Error::QueryReturnedNoRows
        )));
    }

    #[test]
    fn hybrid_breaks_equal_scores_by_path_before_the_cutoff() {
        // Both files rank first in exactly one list, so their RRF scores tie.
        for (keyword, vector) in [("z.md", "a.md"), ("a.md", "z.md")] {
            let mut store = BM25Store::open_in_memory_with(0.0, 0.0, false).unwrap();
            store.upsert(keyword, 100, 6, "marker", None).unwrap();
            store.upsert_vec(vector, &[1.0, 0.0]).unwrap();

            let hits = store.search_hybrid("marker", &[1.0, 0.0], 2).unwrap();
            assert_eq!(hits.len(), 2);
            assert_eq!(hits[0].score, hits[1].score);
            assert_eq!(hits[0].path, "a.md");
            assert_eq!(hits[1].path, "z.md");
            let first = store.search_hybrid("marker", &[1.0, 0.0], 1).unwrap();
            assert_eq!(first[0].path, hits[0].path);
        }
    }

    #[test]
    fn hybrid_keeps_vector_fallback_for_query_errors() {
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert_vec("vector.md", &[1.0, 0.0]).unwrap();
        s.conn.execute_batch("DROP TABLE files_fts").unwrap();

        let hits = s.search_hybrid("deploymentmarker", &[1.0, 0.0], 5).unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].path, "vector.md");
    }

    #[test]
    fn large_limits_keep_both_hybrid_sources() {
        let mut store = BM25Store::open_in_memory().unwrap();
        store.upsert("text.md", 0, 6, "needle", None).unwrap();
        store.upsert_vec("vector.md", &[1.0, 0.0]).unwrap();

        // Doubling this first large limit used to wrap to zero in release.
        for limit in [2, usize::MAX / 2 + 1, usize::MAX] {
            let hits = store.search_hybrid("needle", &[1.0, 0.0], limit).unwrap();
            let mut paths: Vec<_> = hits.iter().map(|hit| hit.path.as_str()).collect();
            paths.sort_unstable();
            assert_eq!(paths, ["text.md", "vector.md"], "limit {limit}");
        }
    }

    #[test]
    fn large_limits_keep_short_query_candidates() {
        let mut store = BM25Store::open_in_memory().unwrap();
        for path in ["one.md", "two.md"] {
            store.upsert(path, 0, 2, "go", None).unwrap();
        }

        // A short token uses LIKE. The second query also needs its OR retry.
        for query in ["go", "go absent"] {
            for limit in [0, 1, 2, usize::MAX / 4 + 1, usize::MAX] {
                let hits = store.search(query, limit, false).unwrap();
                assert_eq!(hits.len(), limit.min(2), "{query}, limit {limit}");
            }
        }
    }

    #[test]
    fn large_limits_bind_a_positive_sqlite_limit() {
        let params = match_bind("needle", usize::MAX, &None, &None);
        assert!(matches!(params[1], rusqlite::types::Value::Integer(n) if n > 0));
    }

    #[test]
    fn search_handles_chinese() {
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("a.md", 0, 0, "你好世界 hello", None).unwrap();
        let hits = s.search("hello", 5, true).unwrap();
        assert_eq!(hits.len(), 1);
    }

    #[test]
    fn search_two_char_cjk_query_recalls_via_like_fallback() {
        // Regression for issue #1254: the trigram tokenizer needs ≥3 chars
        // per term, so a 2-char CJK word like "花名" silently returned
        // zero hits via the MATCH path. The LIKE fallback must recall it.
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("notes/observed/x.md", 0, 0, "用户的花名是\"小云\"。", None)
            .unwrap();
        s.upsert("notes/other.md", 0, 0, "无关内容 weather report", None)
            .unwrap();

        // 2-char term that previously returned 0 hits.
        let hits = s.search("花名", 5, true).unwrap();
        assert_eq!(hits.len(), 1, "花名 should recall the observed note");
        assert_eq!(hits[0].path, "notes/observed/x.md");
        // Snippet should bracket the matched term.
        assert!(hits[0].snippet.contains("«花名»"));

        // The other 2-char term in the same body also recalls.
        let hits = s.search("小云", 5, true).unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].path, "notes/observed/x.md");
    }

    #[test]
    fn search_three_char_cjk_still_uses_trigram() {
        // 3-char terms must keep working through the BM25/trigram path
        // (the fallback must not swallow queries trigram can serve).
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("a.md", 0, 0, "用户的花名是小云", None).unwrap();
        let hits = s.search("花名是", 5, true).unwrap();
        assert_eq!(hits.len(), 1);
    }

    #[test]
    fn search_mixed_short_and_long_tokens_and_joins() {
        // "花名 小云" — both terms 2 chars → LIKE fallback, AND-joined:
        // only bodies containing both substrings should match.
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("both.md", 0, 0, "花名叫做小云没错", None).unwrap();
        s.upsert("only_one.md", 0, 0, "这里只有花名没有别的", None)
            .unwrap();
        let hits = s.search("花名 小云", 5, true).unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(paths, vec!["both.md"]);
    }

    #[test]
    fn search_like_respects_agent_scope() {
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("own.md", 0, 0, "花名是小云", Some("alpha"))
            .unwrap();
        s.upsert("other.md", 0, 0, "花名是大云", Some("beta"))
            .unwrap();
        s.upsert("legacy.md", 0, 0, "花名是老云", None).unwrap();

        // isolated:alpha sees only its own — not beta, not the unscoped row.
        let hits = s
            .search_scoped("花名", 10, true, Some("isolated:alpha"), None)
            .unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(paths, vec!["own.md"]);

        // filter:alpha sees its own + unscoped, never beta.
        let hits = s
            .search_scoped("花名", 10, true, Some("filter:alpha"), None)
            .unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert!(paths.contains(&"own.md"));
        assert!(paths.contains(&"legacy.md"));
        assert!(!paths.contains(&"other.md"));
    }

    /// Regression for GH-4366: `category` used to be applied in Rust *after*
    /// the SQL `LIMIT top_k`, so a category whose facts ranked below the
    /// unfiltered window came back empty even though matching rows existed.
    #[test]
    fn search_category_filters_in_sql_before_limit() {
        let mut s = BM25Store::open_in_memory().unwrap();
        // Six lesson facts repeat every query term (bm25 ranks them high);
        // six interest facts mention two of them once (ranked below).
        for i in 0..6 {
            s.upsert(
                &format!("facts/lesson/01JLESSON{i}.md"),
                100,
                10,
                &format!(
                    "quantum lattice dynamics quantum lattice dynamics \
                     quantum lattice dynamics variant {i}"
                ),
                None,
            )
            .unwrap();
            s.upsert(
                &format!("facts/interest/01JINTEREST{i}.md"),
                100,
                10,
                "the agent noted a quantum lattice once",
                None,
            )
            .unwrap();
        }

        // Premise: the unfiltered top-5 window is entirely lesson facts, so a
        // post-LIMIT filter would have nothing left to return.
        let all = s
            .search_scoped("quantum lattice dynamics", 5, true, None, None)
            .unwrap();
        assert_eq!(all.len(), 5, "expected a full top_k window");
        assert!(
            all.iter().all(|h| h.path.starts_with("facts/lesson/")),
            "premise broken, the top-5 window is not all lesson facts: {all:?}"
        );

        // The AND query matches no interest fact, so this also exercises the
        // OR-quoted retry carrying the category filter.
        let hits = s
            .search_scoped("quantum lattice dynamics", 5, true, None, Some("interest"))
            .unwrap();
        assert_eq!(hits.len(), 5, "expected a full top_k of interest hits");
        assert!(
            hits.iter().all(|h| h.path.starts_with("facts/interest/")),
            "category=interest returned other paths: {hits:?}"
        );

        // An unknown category is a non-matching path prefix, not an error.
        let hits = s
            .search_scoped("quantum lattice dynamics", 5, true, None, Some("nope"))
            .unwrap();
        assert!(hits.is_empty());

        // Non-fact paths never match the facts/<category>/ prefix.
        s.upsert(
            "notes/interest/x.md",
            100,
            10,
            "quantum lattice dynamics",
            None,
        )
        .unwrap();
        let hits = s
            .search_scoped("quantum lattice dynamics", 5, true, None, Some("interest"))
            .unwrap();
        assert!(
            !hits.iter().any(|h| h.path.starts_with("notes/")),
            "category filter leaked a non-fact path: {hits:?}"
        );
    }

    /// The short-CJK LIKE fallback must score every matching row before the
    /// final `top_k` truncation. Limiting the unordered AND query in SQL drops
    /// high-frequency rows that sit past the initial pool.
    #[test]
    fn search_like_and_path_scores_all_matches_before_truncating() {
        let mut s = BM25Store::open_in_memory().unwrap();
        for i in 0..12 {
            s.upsert(
                &format!("weak-{i:02}.md"),
                0,
                0,
                "花名 is mentioned once here",
                None,
            )
            .unwrap();
        }
        s.upsert(
            "strong.md",
            0,
            0,
            "花名 花名 花名 repeated in the late document",
            None,
        )
        .unwrap();

        let hits = s.search("花名", 2, true).unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(paths.len(), 2);
        assert_eq!(
            paths[0], "strong.md",
            "high-frequency row past the old top_k*4 pool must be scored: {paths:?}"
        );
    }

    /// The short-CJK LIKE fallback must filter by category before its own
    /// `LIMIT`, and must combine with the agent-scope filter.
    #[test]
    fn search_like_category_filters_before_limit() {
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("facts/lesson/01JCJK0.md", 100, 10, "花名是小云", None)
            .unwrap();
        s.upsert(
            "facts/interest/01JCJK1.md",
            100,
            10,
            "花名是大云",
            Some("alpha"),
        )
        .unwrap();
        s.upsert(
            "facts/interest/01JCJK2.md",
            100,
            10,
            "花名是老云",
            Some("beta"),
        )
        .unwrap();

        let hits = s
            .search_scoped("花名", 10, true, None, Some("interest"))
            .unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(paths.len(), 2, "expected both interest facts: {paths:?}");

        // Category + isolated agent scope together.
        let hits = s
            .search_scoped("花名", 10, true, Some("isolated:alpha"), Some("interest"))
            .unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(paths, vec!["facts/interest/01JCJK1.md"]);

        // The lesson fact is untouched by an interest filter.
        let hits = s
            .search_scoped("花名", 10, true, None, Some("lesson"))
            .unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(paths, vec!["facts/lesson/01JCJK0.md"]);
    }

    #[test]
    fn category_glob_pattern_escapes_wildcards() {
        assert_eq!(category_glob_pattern("lesson"), "facts/lesson/*");
        // `*`, `?` and `[` would otherwise widen the prefix or stand in for an
        // arbitrary character; a bracket class pins each to itself.
        assert_eq!(category_glob_pattern("a*b"), "facts/a[*]b/*");
        assert_eq!(category_glob_pattern("a?b"), "facts/a[?]b/*");
        assert_eq!(category_glob_pattern("a[b"), "facts/a[[]b/*");
        // `]` and `^` are literal outside a class, and GLOB has no backslash
        // escape, so neither is touched.
        assert_eq!(category_glob_pattern("a]b^c"), "facts/a]b^c/*");
        assert_eq!(category_glob_pattern("a\\b"), "facts/a\\b/*");
        // A CJK category survives byte-for-byte.
        assert_eq!(category_glob_pattern("花名"), "facts/花名/*");
    }

    /// The escaped metacharacters must match literally once they reach SQL, not
    /// just in the pattern string above.
    #[test]
    fn search_category_glob_metacharacters_are_literal() {
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert(
            "facts/int?rest/01JMETA0.md",
            100,
            10,
            "quantum lattice dynamics",
            None,
        )
        .unwrap();
        s.upsert(
            "facts/intxrest/01JMETA1.md",
            100,
            10,
            "quantum lattice dynamics",
            None,
        )
        .unwrap();

        // `?` matches the literal question mark, and nothing else.
        let hits = s
            .search_scoped("quantum lattice dynamics", 10, true, None, Some("int?rest"))
            .unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(paths, vec!["facts/int?rest/01JMETA0.md"]);

        // The category that `?` would have wildcarded matches its own literal.
        let hits = s
            .search_scoped("quantum lattice dynamics", 10, true, None, Some("intxrest"))
            .unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(paths, vec!["facts/intxrest/01JMETA1.md"]);
    }

    /// Regression for the P2 review on this PR: SQLite `LIKE` folds ASCII case,
    /// so pushing the filter into SQL as a `LIKE` made `category="interest"`
    /// match `facts/Interest/` too — the Rust-side `filter_by_category` it
    /// replaced compared with a case-sensitive `==`. The wrong-case file did not
    /// merely leak into the results, it occupied a `top_k` slot and displaced a
    /// fact from the category actually requested.
    #[test]
    fn search_category_matching_is_case_sensitive() {
        let mut s = BM25Store::open_in_memory().unwrap();
        // Six lowercase-category facts, then one mixed-case sibling that
        // repeats the query terms so bm25 ranks it above all six.
        for i in 0..6 {
            s.upsert(
                &format!("facts/interest/01JINTEREST{i}.md"),
                100,
                10,
                &format!("quantum lattice note about interest topic {i}"),
                None,
            )
            .unwrap();
        }
        s.upsert(
            "facts/Interest/mixedcase.md",
            100,
            10,
            "quantum lattice quantum lattice quantum lattice",
            None,
        )
        .unwrap();

        // Premise: unfiltered, the mixed-case fact is inside the top-5 window,
        // so a case-insensitive filter would spend one of those five slots on
        // it rather than pushing it out before the LIMIT.
        let all = s
            .search_scoped("quantum lattice", 5, true, None, None)
            .unwrap();
        assert_eq!(all.len(), 5, "expected a full top_k window");
        assert!(
            all.iter().any(|h| h.path == "facts/Interest/mixedcase.md"),
            "premise broken, the mixed-case fact is not in the window: {all:?}"
        );

        let hits = s
            .search_scoped("quantum lattice", 5, true, None, Some("interest"))
            .unwrap();
        assert_eq!(
            hits.len(),
            5,
            "expected five lowercase interest hits: {hits:?}"
        );
        assert!(
            hits.iter().all(|h| h.path.starts_with("facts/interest/")),
            "case-insensitive category match leaked facts/Interest/: {hits:?}"
        );

        // And the mixed-case category is reachable on its own terms.
        let hits = s
            .search_scoped("quantum lattice", 5, true, None, Some("Interest"))
            .unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(paths, vec!["facts/Interest/mixedcase.md"]);
    }

    /// Same case-sensitivity requirement on the short-CJK `LIKE` fallback path,
    /// which carries its own `LIMIT` and its own copy of the category filter.
    #[test]
    fn search_like_category_matching_is_case_sensitive() {
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("facts/interest/01JCJKC0.md", 100, 10, "花名是小云", None)
            .unwrap();
        s.upsert("facts/interest/01JCJKC1.md", 100, 10, "花名是大云", None)
            .unwrap();
        s.upsert("facts/Interest/mixedcase.md", 100, 10, "花名是老云", None)
            .unwrap();

        let hits = s
            .search_scoped("花名", 5, true, None, Some("interest"))
            .unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(
            paths,
            vec!["facts/interest/01JCJKC0.md", "facts/interest/01JCJKC1.md"],
            "LIKE fallback conflated facts/Interest/ with facts/interest/"
        );

        let hits = s
            .search_scoped("花名", 5, true, None, Some("Interest"))
            .unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(paths, vec!["facts/Interest/mixedcase.md"]);
    }

    #[test]
    fn search_like_skips_cold_and_superseded() {
        let now_ms = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_millis() as i64;
        let mut s = BM25Store::open_in_memory_with(0.01, 0.3, true).unwrap();
        s.upsert("warm.md", now_ms, 10, "花名是小云", None).unwrap();
        s.upsert("cold.md", now_ms - 100 * 86_400_000, 10, "花名是老云", None)
            .unwrap();
        s.compact(30).unwrap();
        // Normal (exclude_cold) search hides the cold row.
        let hits = s.search("花名", 10, true).unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(paths, vec!["warm.md"]);
        // Deep search (include cold) finds both.
        let hits = s.search("花名", 10, false).unwrap();
        assert_eq!(hits.len(), 2);
    }

    #[test]
    fn search_like_handles_underscore_literal() {
        // `_` survives sanitize_fts_query and is a LIKE wildcard — it must
        // be escaped so "a_" doesn't match "ax". Use a 2-char token so the
        // query takes the LIKE path (trigram needs ≥ 3 chars); a 3-char
        // "a_b" would go through BM25/MATCH and not exercise the LIKE
        // escaping at all.
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("lit.md", 0, 0, "the token is a_b here", None)
            .unwrap();
        s.upsert("wild.md", 0, 0, "the token is axb here", None)
            .unwrap();
        let hits = s.search("a_", 10, true).unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(paths, vec!["lit.md"], "underscore must match literally");
    }

    #[test]
    fn empty_query_errors() {
        let s = BM25Store::open_in_memory().unwrap();
        assert!(matches!(
            s.search("   ", 5, true),
            Err(MemoryError::InvalidArgument(_))
        ));
    }

    #[test]
    fn remove_cascades_to_dir_children() {
        // Regression: pre-fix `remove("notes")` only deleted a row with
        // exact path "notes" and left `notes/a.md` + `notes/sub/b.md`
        // behind as stale FTS hits. With the cascade, removing the dir
        // prefix nukes every descendant in one transaction.
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("notes/a.md", 0, 0, "alpha", None).unwrap();
        s.upsert("notes/sub/b.md", 0, 0, "beta", None).unwrap();
        s.upsert("other/c.md", 0, 0, "gamma", None).unwrap();

        let existed = s.remove("notes").unwrap();
        assert!(existed, "removing a populated prefix must report true");

        let paths = s.known_paths().unwrap();
        assert_eq!(paths, vec!["other/c.md".to_string()]);
        // FTS row for the cascaded body is also gone.
        let hits = s.search("alpha", 5, true).unwrap();
        assert!(hits.is_empty());
    }

    #[test]
    fn ensure_schema_is_idempotent() {
        // Re-opening an existing on-disk DB must be a no-op once schema
        // is at SCHEMA_VERSION; ensure_schema reads user_version and
        // returns early instead of re-running migrations.
        let tmp = tempfile::NamedTempFile::new().unwrap();
        let path = tmp.path();
        {
            let mut s = BM25Store::open_for_test(path).unwrap();
            s.upsert("a.md", 1, 1, "x", None).unwrap();
        }
        // Second open must succeed and preserve data.
        let s = BM25Store::open_for_test(path).unwrap();
        assert_eq!(s.count().unwrap(), 1);
    }

    #[test]
    fn ensure_schema_observes_a_concurrent_migration() {
        use std::cell::RefCell;
        use std::sync::mpsc::{Sender, channel};
        use std::time::Duration;

        thread_local! {
            static BLOCKED: RefCell<Option<Sender<()>>> = const { RefCell::new(None) };
        }

        let tmp = tempfile::NamedTempFile::new().unwrap();
        let mut first = Connection::open(tmp.path()).unwrap();
        first.pragma_update(None, "journal_mode", "WAL").unwrap();
        let tx = first.transaction().unwrap();
        BM25Store::migrate_0_to_1(&tx).unwrap();
        BM25Store::migrate_1_to_2(&tx).unwrap();
        tx.execute_batch(
            "INSERT INTO files (rowid, path, mtime_ms, size, indexed_at)
             VALUES (1, 'notes/kept.md', 1, 6, '2026-10-29');
             INSERT INTO files_fts (rowid, path, body)
             VALUES (1, 'notes/kept.md', 'quartz');",
        )
        .unwrap();
        tx.pragma_update(None, "user_version", 2).unwrap();
        tx.commit().unwrap();

        let tx = first
            .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
            .unwrap();
        BM25Store::migrate_2_to_3(&tx).unwrap();
        tx.pragma_update(None, "user_version", 3).unwrap();
        let (blocked_tx, blocked_rx) = channel();
        let path = tmp.path().to_path_buf();
        let second = std::thread::spawn(move || {
            let mut conn = Connection::open(path).unwrap();
            BLOCKED.with(|slot| *slot.borrow_mut() = Some(blocked_tx));
            conn.busy_handler(Some(|attempt| {
                BLOCKED.with(|slot| {
                    if let Some(sender) = slot.borrow_mut().take() {
                        sender.send(()).unwrap();
                    }
                });
                std::thread::sleep(Duration::from_millis(1));
                attempt < 5_000
            }))
            .unwrap();
            BM25Store::ensure_schema(&mut conn)
        });

        blocked_rx.recv_timeout(Duration::from_secs(5)).unwrap();
        tx.commit().unwrap();
        second
            .join()
            .unwrap()
            .expect("another client already applied the pending migration");
        assert_eq!(
            first
                .query_row("PRAGMA user_version", [], |row| row.get::<_, i64>(0))
                .unwrap(),
            SCHEMA_VERSION
        );
        let store = BM25Store::open_for_test(tmp.path()).unwrap();
        assert_eq!(
            store.search("quartz", 5, true).unwrap()[0].path,
            "notes/kept.md"
        );
    }

    #[test]
    fn concurrent_open_initializes_a_new_database() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("bm25.db");
        let ready = std::sync::Arc::new(std::sync::Barrier::new(8));
        let clients: Vec<_> = (0..8)
            .map(|_| {
                let path = path.clone();
                let ready = ready.clone();
                std::thread::spawn(move || {
                    ready.wait();
                    BM25Store::open_for_test(&path)
                })
            })
            .collect();
        let results: Vec<_> = clients.into_iter().map(|c| c.join().unwrap()).collect();
        for (client, result) in results.into_iter().enumerate() {
            let mut store = result.expect("every client must retain a usable index");
            store
                .upsert(&format!("notes/{client}.md"), 1, 6, "quartz", None)
                .unwrap();
            assert!(!store.search("quartz", 8, true).unwrap().is_empty());
        }
        let store = BM25Store::open_for_test(&path).unwrap();
        assert_eq!(store.count().unwrap(), 8);
    }

    #[test]
    fn ensure_schema_rejects_newer_db() {
        // Simulate a DB written by a future binary (user_version > SCHEMA_VERSION).
        // ensure_schema must refuse to operate rather than risk corrupting
        // rows it doesn't understand.
        let tmp = tempfile::NamedTempFile::new().unwrap();
        let path = tmp.path();
        {
            let conn = Connection::open(path).unwrap();
            conn.execute_batch("PRAGMA user_version = 999;").unwrap();
        }
        // BM25Store doesn't impl Debug (Connection isn't Debug), so we
        // collect the error message by hand for the assertion.
        let err_msg = match BM25Store::open_for_test(path) {
            Ok(_) => "Ok(BM25Store)".to_string(),
            Err(e) => format!("Err({e})"),
        };
        assert!(
            err_msg.contains("downgrade"),
            "expected downgrade-refusal error, got: {err_msg}"
        );
    }

    #[test]
    fn upsert_waits_for_a_concurrent_writer() {
        use std::sync::mpsc::{RecvTimeoutError, channel};
        use std::time::Duration;

        let tmp = tempfile::NamedTempFile::new().unwrap();
        let mut store = BM25Store::open_for_test(tmp.path()).unwrap();
        let holder = Connection::open(tmp.path()).unwrap();
        holder.execute_batch("BEGIN IMMEDIATE").unwrap();
        let (result_tx, result_rx) = channel();
        let writer = std::thread::spawn(move || {
            let result = store.upsert("locked.md", 1, 6, "quartz", None);
            result_tx.send(result).unwrap();
            store
        });

        let early_result = result_rx.recv_timeout(Duration::from_millis(100));
        holder.execute_batch("ROLLBACK").unwrap();
        assert!(matches!(early_result, Err(RecvTimeoutError::Timeout)));
        result_rx
            .recv_timeout(Duration::from_secs(5))
            .unwrap()
            .unwrap();
        let store = writer.join().unwrap();
        assert_eq!(
            store.search("quartz", 5, false).unwrap()[0].path,
            "locked.md"
        );
    }

    #[test]
    fn upsert_replaces_fts_row_atomically() {
        // Regression: pre-fix the files / files_fts updates ran outside
        // a transaction. A crash between the two left files with the
        // new mtime but no FTS row (or vice versa). With the transaction
        // wrap, a successful upsert always has both, and a successful
        // remove always has neither.
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("doc.md", 1, 5, "alpha", None).unwrap();
        // Re-upsert with new body; FTS row should match the new body.
        s.upsert("doc.md", 2, 5, "omega", None).unwrap();
        let hits = s.search("omega", 5, true).unwrap();
        assert_eq!(hits.len(), 1);
        let hits = s.search("alpha", 5, true).unwrap();
        assert!(hits.is_empty(), "old FTS body should be gone");
    }

    #[test]
    fn time_decay_function() {
        let now_ms = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_millis() as i64;

        // Recent file (0 days old) → decay ≈ 1.0
        let recent = super::time_decay(now_ms, 0.01);
        assert!(recent > 0.99);

        // 7 days old → exp(-0.01 * 7) ≈ 0.93
        let week_old = super::time_decay(now_ms - 7 * 86_400_000, 0.01);
        assert!((week_old - 0.932).abs() < 0.01);

        // 69 days old (half-life) → exp(-0.01 * 69) ≈ 0.50
        let half_life = super::time_decay(now_ms - 69 * 86_400_000, 0.01);
        assert!((half_life - 0.50).abs() < 0.02);

        // 365 days old → exp(-0.01 * 365) ≈ 0.026
        let year_old = super::time_decay(now_ms - 365 * 86_400_000, 0.01);
        assert!(year_old < 0.03);

        // Lambda = 0 → no decay, always 1.0
        let no_decay = super::time_decay(now_ms - 1000 * 86_400_000, 0.0);
        assert_eq!(no_decay, 1.0);
    }

    #[test]
    fn search_applies_recency_before_limiting_match_results() {
        let mut s = BM25Store::open_in_memory_with(1.0, 1.0, true).unwrap();
        s.upsert("old.md", 0, 72, &"orbit ".repeat(12), None)
            .unwrap();
        s.upsert("new.md", i64::MAX, 5, "orbit", None).unwrap();

        for query in ["orbit", "orbit absentword"] {
            let all = s.search(query, 2, true).unwrap();
            assert_eq!(all[0].path, "new.md");
            let first = s.search(query, 1, true).unwrap();
            assert_eq!(first.len(), 1);
            assert_eq!(first[0].path, all[0].path, "{query}");
            assert!(s.search(query, 0, true).unwrap().is_empty());
        }
    }

    #[test]
    fn search_breaks_match_ties_by_path_before_limiting() {
        for (lambda, alpha) in [(1.0, 1.0), (0.0, 1.0), (1.0, 0.0)] {
            let mut s = BM25Store::open_in_memory_with(lambda, alpha, true).unwrap();
            for path in ["z.md", "c.md", "b.md", "a.md"] {
                s.upsert(path, 0, 5, "orbit", None).unwrap();
            }
            for query in ["orbit", "orbit absentword"] {
                let hits = s.search(query, 2, true).unwrap();
                assert_eq!(hits[0].path, "a.md");
                assert_eq!(hits[1].path, "b.md");
            }
        }
    }

    #[test]
    fn search_ranks_recent_higher() {
        // Two files with the same content but different mtimes.
        // The more recent one should rank higher (identical bm25 relevance,
        // so the recency boost is the only thing that can separate them).
        let now_ms = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_millis() as i64;

        let mut s = BM25Store::open_in_memory_with(0.01, 0.3, true).unwrap();
        // Old file: mtime 100 days ago
        s.upsert(
            "old.md",
            now_ms - 100 * 86_400_000,
            20,
            "rust ownership rules",
            None,
        )
        .unwrap();
        // New file: mtime just now
        s.upsert("new.md", now_ms, 20, "rust ownership rules", None)
            .unwrap();

        let hits = s.search("rust", 5, true).unwrap();
        assert_eq!(hits.len(), 2);
        // The new file should rank higher (same relevance, larger decay boost)
        assert_eq!(hits[0].path, "new.md");
        assert_eq!(hits[1].path, "old.md");
    }

    #[test]
    fn negative_lambda_inverts_recency_ranking() {
        // The damage `AppConfig::validate` now refuses to load: `time_decay`
        // computes `exp(-lambda * age_days)`, so a negative lambda makes the
        // factor *grow* with age. Same corpus as `search_ranks_recent_higher`
        // — identical bodies, so identical BM25 relevance, and the recency
        // boost is the only thing that can separate the two rows — but the
        // ordering comes out inverted: every auto-recall query starts
        // preferring the stale memory. The store consumes the value verbatim
        // (it has no way to tell a deliberate setting from a sign typo), so
        // the guard belongs at the config boundary, asserted at the end.
        let now_ms = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_millis() as i64;

        let mut s = BM25Store::open_in_memory_with(-0.01, 0.3, true).unwrap();
        s.upsert(
            "old.md",
            now_ms - 100 * 86_400_000,
            20,
            "rust ownership rules",
            None,
        )
        .unwrap();
        s.upsert("new.md", now_ms, 20, "rust ownership rules", None)
            .unwrap();

        let hits = s.search("rust", 5, true).unwrap();
        assert_eq!(hits.len(), 2);
        assert_eq!(
            hits[0].path, "old.md",
            "a negative lambda must invert the recency ordering; if this \
             flips, the score no longer depends on the sign of the decay \
             exponent and this test documents nothing"
        );

        // The config guard is what keeps that lambda out of a real store.
        let mut cfg = crate::config::AppConfig::default();
        cfg.memory.index.time_decay_lambda = -0.01;
        assert!(cfg.validate().is_err(), "negative lambda must be rejected");
    }

    /// Corpus for the relevance-ordering tests below.
    ///
    /// Four unrelated documents keep `walrus` a discriminative term: with
    /// only the two matching rows in the table its IDF goes negative and
    /// every bm25 value collapses towards zero, which hides ordering bugs.
    /// `lambda = alpha = 0` disables the recency boost and every row shares
    /// one mtime, so whatever order comes out is produced by relevance
    /// alone.
    fn relevance_corpus() -> BM25Store {
        let mut s = BM25Store::open_in_memory_with(0.0, 0.0, true).unwrap();
        let now_ms = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_millis() as i64;
        // Same term six times in a short document: the strongest match.
        s.upsert(
            "strong.md",
            now_ms,
            20,
            "walrus walrus walrus walrus walrus walrus",
            None,
        )
        .unwrap();
        // Same term once in a long document: a real but much weaker match.
        s.upsert(
            "weak.md",
            now_ms,
            20,
            &format!("walrus {}", "plain filler words ".repeat(40)),
            None,
        )
        .unwrap();
        for (i, body) in [
            "notes about the compiler and its borrow checker",
            "a recipe for tomato soup with basil",
            "meeting notes on the quarterly roadmap",
            "an unrelated essay on medieval bookbinding",
        ]
        .iter()
        .enumerate()
        {
            s.upsert(&format!("filler{i}.md"), now_ms, 20, body, None)
                .unwrap();
        }
        s
    }

    #[test]
    fn search_ranks_the_stronger_bm25_match_first() {
        // Regression: the scorer used to add the recency boost to the raw
        // (negative-is-better) `bm25()` value and sort descending, so the
        // weakest matched row was reported first. `memory_search`,
        // `memory_about` and the OpenClaw auto-recall hook all present
        // results in the order they arrive, and `search_hybrid_inner`
        // derives its RRF weight from that position.
        let s = relevance_corpus();

        let hits = s.search("walrus", 5, true).unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(
            paths,
            vec!["strong.md", "weak.md"],
            "the document that repeats the query term must outrank the one \
             that mentions it once in passing; got {paths:?} with scores {:?}",
            hits.iter().map(|h| h.score).collect::<Vec<_>>()
        );
    }

    #[test]
    fn search_reports_one_score_convention_on_every_path() {
        // `search_like` (any term < 3 chars) and `search_vec` both report
        // "higher is better". The BM25 path must not hand the same
        // `SearchHit::score` field the opposite convention, or a client
        // cannot order hits at all — the auto-recall hook fuses results from
        // several queries by rank. The two keyword paths are also
        // non-negative, which `search_vec`'s cosine is not.
        let s = relevance_corpus();

        let bm25_hits = s.search("walrus", 5, true).unwrap();
        assert_eq!(bm25_hits.len(), 2);
        assert!(
            bm25_hits[0].score > 0.0,
            "a discriminative term has a positive IDF, so its BM25 relevance \
             must land above zero; got {}",
            bm25_hits[0].score
        );
        assert!(
            bm25_hits[0].score > bm25_hits[1].score,
            "scores must descend with relevance: {} vs {}",
            bm25_hits[0].score,
            bm25_hits[1].score
        );

        // "wa" is below the trigram tokenizer's 3-char floor, so the same
        // corpus is served by the LIKE fallback: substring frequency 6 vs 1.
        let like_hits = s.search("wa", 5, true).unwrap();
        assert_eq!(like_hits.len(), 2);
        assert_eq!(like_hits[0].path, "strong.md");
        assert!(like_hits[0].score > 0.0);
        assert!(
            like_hits[0].score > like_hits[1].score,
            "scores must descend with relevance: {} vs {}",
            like_hits[0].score,
            like_hits[1].score
        );
    }

    #[test]
    fn search_no_decay_behaves_same() {
        // With lambda=0, time decay is disabled — all files get decay=1.0.
        let now_ms = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_millis() as i64;

        let mut s = BM25Store::open_in_memory_with(0.0, 0.0, true).unwrap();
        s.upsert(
            "old.md",
            now_ms - 365 * 86_400_000,
            20,
            "ancient rust facts",
            None,
        )
        .unwrap();
        s.upsert("new.md", now_ms, 20, "modern python tricks", None)
            .unwrap();

        // Both searches should still work; the scores just don't discriminate by time.
        let hits1 = s.search("ancient", 5, true).unwrap();
        assert_eq!(hits1.len(), 1);
        assert_eq!(hits1[0].path, "old.md");
        let hits2 = s.search("python", 5, true).unwrap();
        assert_eq!(hits2.len(), 1);
        assert_eq!(hits2[0].path, "new.md");
    }

    #[test]
    fn compact_rolls_back_when_a_cold_mark_fails() {
        let mut s = BM25Store::open_in_memory().unwrap();
        for path in ["first.md", "second.md"] {
            s.upsert(path, 0, 20, "ancient wisdom", None).unwrap();
        }
        // Fail after one successful update, independently of SELECT order.
        s.conn
            .execute_batch(
                "CREATE TRIGGER fail_cold_mark BEFORE UPDATE OF is_cold ON files
                 WHEN NEW.is_cold = 1
                   AND (SELECT COUNT(*) FROM files WHERE is_cold = 1) > 0
                 BEGIN SELECT RAISE(ABORT, 'cold mark failed'); END;",
            )
            .unwrap();

        let error = s.compact(30).unwrap_err();
        assert!(matches!(error, MemoryError::Sqlite(_)));
        assert_eq!(s.warm_cold_counts().unwrap(), (2, 0));
        assert_eq!(s.search("ancient", 10, true).unwrap().len(), 2);

        s.conn.execute_batch("DROP TRIGGER fail_cold_mark").unwrap();
        assert_eq!(s.compact(30).unwrap(), 2);
        assert_eq!(s.warm_cold_counts().unwrap(), (0, 2));
        assert_eq!(s.compact(30).unwrap(), 0);
        assert_eq!(s.search_deep("ancient", 10).unwrap().len(), 2);
    }

    #[test]
    fn compact_reports_candidate_decode_errors() {
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("valid.md", 0, 20, "ancient wisdom", None).unwrap();
        s.upsert("corrupt.md", 0, 20, "ancient wisdom", None)
            .unwrap();
        // SQLite permits BLOB values in this TEXT column. Compaction must
        // report an unreadable candidate instead of silently skipping it.
        s.conn
            .execute(
                "UPDATE files SET path = X'00' WHERE path = 'corrupt.md'",
                [],
            )
            .unwrap();

        let error = s.compact(30).unwrap_err();
        assert!(matches!(error, MemoryError::Sqlite(_)));
        assert_eq!(s.warm_cold_counts().unwrap(), (2, 0));
    }

    #[test]
    fn compact_marks_old_files_cold() {
        let now_ms = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_millis() as i64;

        let mut s = BM25Store::open_in_memory_with(0.01, 0.3, true).unwrap();
        // Fresh file (5 days old, access_count=0)
        s.upsert(
            "fresh.md",
            now_ms - 5 * 86_400_000,
            20,
            "recent knowledge",
            None,
        )
        .unwrap();
        // Old file (60 days old, access_count=0)
        s.upsert(
            "old.md",
            now_ms - 60 * 86_400_000,
            20,
            "ancient wisdom",
            None,
        )
        .unwrap();

        // Compact with 30-day threshold.
        let compacted = s.compact(30).unwrap();
        assert_eq!(compacted, 1); // only old.md should be compacted

        // Normal search should not see old.md (excluded by is_cold filter).
        let hits = s.search("ancient", 5, true).unwrap();
        assert!(
            hits.is_empty(),
            "cold file should not appear in normal search"
        );

        // Deep search should still find it.
        let hits = s.search("ancient", 5, false).unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].path, "old.md");

        // Fresh file should still be visible.
        let hits = s.search("recent", 5, true).unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].path, "fresh.md");
    }

    #[test]
    fn compact_unrepresentable_cold_after_days_does_not_overflow() {
        // `cold_after_days` above `i64::MAX / 86_400_000` overflowed the
        // day-to-millisecond multiply: a panic in debug builds, a wrapped
        // cutoff in release builds. Either way the warm set was lost.
        let now_ms = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_millis() as i64;

        let mut s = BM25Store::open_in_memory_with(0.01, 0.3, true).unwrap();
        s.upsert("fresh.md", now_ms, 20, "recent knowledge", None)
            .unwrap();
        s.upsert(
            "old.md",
            now_ms - 3650 * 86_400_000,
            20,
            "ancient wisdom",
            None,
        )
        .unwrap();

        let compacted = s.compact(i64::MAX as u64).unwrap();
        assert_eq!(
            compacted, 0,
            "a threshold that cannot be expressed in milliseconds must cool nothing"
        );
        let (warm, cold) = s.warm_cold_counts().unwrap();
        assert_eq!((warm, cold), (2, 0));

        // Both files stay in normal search, the ten-year-old one included.
        let hits = s.search("recent", 5, true).unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].path, "fresh.md");
        let hits = s.search("ancient", 5, true).unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].path, "old.md");
    }

    #[test]
    fn compact_out_of_range_cold_after_days_keeps_warm_set() {
        // `u64::MAX` narrowed to `-1` day, so the cutoff landed one day in the
        // future and every never-accessed file -- including one written moments
        // ago -- was marked cold.
        let now_ms = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_millis() as i64;

        let mut s = BM25Store::open_in_memory_with(0.01, 0.3, true).unwrap();
        s.upsert("fresh.md", now_ms, 20, "recent knowledge", None)
            .unwrap();

        let compacted = s.compact(u64::MAX).unwrap();
        assert_eq!(
            compacted, 0,
            "an out-of-range threshold must not archive the warm set"
        );
        let hits = s.search("recent", 5, true).unwrap();
        assert_eq!(hits.len(), 1, "fresh file must stay searchable");
        assert_eq!(hits[0].path, "fresh.md");
    }

    #[test]
    fn compact_out_of_range_cold_after_days_keeps_minimum_mtime_row() {
        // `i64::MIN` is the boundary the saturated cutoff must still refuse to
        // cool. Subtracting a fallback `i64::MAX` span from a positive clock
        // stopped one short of it, so this row used to be archived.
        let mut s = BM25Store::open_in_memory_with(0.01, 0.3, true).unwrap();
        s.upsert("oldest.md", i64::MIN, 20, "minimum mtime", None)
            .unwrap();

        // Neither overflow path -- a day count too big to widen, or a span too
        // big to multiply -- may cool it.
        for days in [i64::MAX as u64, u64::MAX] {
            assert_eq!(
                s.compact(days).unwrap(),
                0,
                "cold_after_days={days} is not expressible in milliseconds, \
                 so nothing is old enough to go cold"
            );
            assert_eq!(s.warm_cold_counts().unwrap(), (1, 0));
        }
    }

    #[test]
    fn warm_cold_counts() {
        let now_ms = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_millis() as i64;

        let mut s = BM25Store::open_in_memory_with(0.01, 0.3, true).unwrap();
        s.upsert("warm.md", now_ms, 20, "warm content", None)
            .unwrap();
        s.upsert("old1.md", now_ms - 50 * 86_400_000, 20, "old1", None)
            .unwrap();
        s.upsert("old2.md", now_ms - 100 * 86_400_000, 20, "old2", None)
            .unwrap();

        let (warm, cold) = s.warm_cold_counts().unwrap();
        assert_eq!(warm, 3);
        assert_eq!(cold, 0);

        s.compact(30).unwrap();
        let (warm, cold) = s.warm_cold_counts().unwrap();
        assert_eq!(warm, 1); // warm.md
        assert_eq!(cold, 2); // old1.md + old2.md
    }

    #[test]
    fn compact_excludes_cold_from_normal_search() {
        let now_ms = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_millis() as i64;

        let mut s = BM25Store::open_in_memory_with(0.01, 0.3, true).unwrap();
        s.upsert(
            "old.md",
            now_ms - 50 * 86_400_000,
            20,
            "very old unique keyword",
            None,
        )
        .unwrap();

        // Before compact: visible in search.
        let hits = s.search("unique", 5, true).unwrap();
        assert_eq!(hits.len(), 1);

        // Compact.
        s.compact(30).unwrap();

        // After compact: not visible in normal search (cold filter).
        let hits = s.search("unique", 5, true).unwrap();
        assert!(hits.is_empty());

        // But visible in deep search.
        let hits = s.search("unique", 5, false).unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].path, "old.md");
    }

    #[test]
    fn detect_conflicts_finds_similar_files() {
        let mut s = BM25Store::open_in_memory_with(0.01, 0.3, true).unwrap();
        s.upsert("user-pref.md", 100, 50, "用户偏好 rust 系统编程", None)
            .unwrap();

        // Search for similar content (shares key terms).
        let conflicts = s.detect_conflicts("用户偏好 rust", -2.0).unwrap();
        assert_eq!(conflicts.len(), 1);
        assert_eq!(conflicts[0].0, "user-pref.md");
    }

    #[test]
    fn detect_conflicts_no_match() {
        let mut s = BM25Store::open_in_memory_with(0.01, 0.3, true).unwrap();
        s.upsert("cooking.md", 100, 50, "如何制作意大利面", None)
            .unwrap();

        // Unrelated query should not match.
        let conflicts = s.detect_conflicts("rust ownership rules", -2.0).unwrap();
        assert!(conflicts.is_empty());
    }

    #[test]
    fn detect_conflicts_short_cjk_uses_like_fallback() {
        // Regression: a 2-char CJK query term produces zero trigram tokens,
        // so MATCH silently returned nothing and a duplicate memory with
        // that keyword slipped past conflict detection. The LIKE fallback
        // must catch it (see review finding #1).
        let mut s = BM25Store::open_in_memory_with(0.01, 0.3, true).unwrap();
        s.upsert("dup.md", 100, 50, "花名登记为小云", None).unwrap();
        s.upsert("other.md", 100, 50, "完全无关的内容", None)
            .unwrap();
        let conflicts = s.detect_conflicts("花名", -2.0).unwrap();
        assert_eq!(conflicts.len(), 1);
        assert_eq!(conflicts[0].0, "dup.md");
    }

    #[test]
    fn search_like_mixed_short_and_long_tokens() {
        // A single short token pulls the whole query into the LIKE path; long
        // tokens keep AND semantics (all terms must appear). This is the
        // documented recall-over-ranking tradeoff, here pinned as a test
        // (see review finding #5).
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert("both.md", 0, 0, "花名 reversible compression", None)
            .unwrap();
        s.upsert("short_only.md", 0, 0, "花名 unrelated content", None)
            .unwrap();
        s.upsert("long_only.md", 0, 0, "reversible compression no cjk", None)
            .unwrap();
        let hits = s.search("花名 reversible", 10, true).unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(
            paths,
            vec!["both.md"],
            "LIKE path AND-joins short + long tokens"
        );
    }

    #[test]
    fn search_like_or_fallback_recalls_partial_matches() {
        // Regression for issue #2040: auto-recall keyword queries like
        // "um figure runs" contain a 2-char filler token ("um") that pulls
        // the query into the LIKE path, and "um" appears in no memory —
        // the AND query returns zero rows. The OR fallback must still
        // recall the document matching the remaining tokens.
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert(
            "billing.md",
            0,
            0,
            "Billing system runs on PostgreSQL. The slow query on invoices \
             was optimized with a composite index.",
            None,
        )
        .unwrap();
        s.upsert("other.md", 0, 0, "rate limiter token bucket", None)
            .unwrap();

        let hits = s.search("um figure runs query", 10, true).unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(
            paths,
            vec!["billing.md"],
            "OR fallback must surface partial matches when AND finds none"
        );

        // Single-token miss: no OR retry possible, stays empty.
        let hits = s.search("um", 10, true).unwrap();
        assert!(hits.is_empty());
    }

    #[test]
    fn search_like_or_fallback_ranks_before_pool_truncation() {
        // Regression for review finding on #2040 fix: the OR retry has no
        // natural SQL order, so LIMIT could drop a strong multi-token match
        // while keeping weak single-token rows. With 60 weak rows (only
        // "is" matches) and one strong row inserted last, the ORDER BY
        // matched-token-count must pull the strong row into the pool.
        let mut s = BM25Store::open_in_memory().unwrap();
        for i in 0..60 {
            s.upsert(
                &format!("weak-{i:02}.md"),
                0,
                0,
                "this is filler content without the rare terms",
                None,
            )
            .unwrap();
        }
        s.upsert(
            "target.md",
            0,
            0,
            "is needle one, needle two, needle three",
            None,
        )
        .unwrap();

        // "zz" is absent everywhere → AND returns 0 → OR retry. "is" is
        // 2 chars so the query takes the LIKE path.
        let hits = s.search("is needle zz", 5, true).unwrap();
        assert_eq!(hits.len(), 5);
        assert_eq!(
            hits[0].path, "target.md",
            "strong multi-token match must survive the OR pool limit"
        );
    }

    #[test]
    fn search_like_or_fallback_snippet_anchors_on_present_token() {
        // Regression for review finding on #2040 fix: OR-fallback rows may
        // lack the globally shortest token ("um"), and the old
        // shortest-token needle degraded the snippet to the first 24 chars
        // of the body. The needle must come from a token present in the
        // row, so the auto-recall adapter (which injects only the snippet)
        // shows matched content.
        let mut s = BM25Store::open_in_memory().unwrap();
        let preamble = "unrelated preamble text that goes on and on for quite a while before anything relevant shows up. ";
        s.upsert(
            "late-match.md",
            0,
            0,
            &format!("{preamble}The Needle appears only here."),
            None,
        )
        .unwrap();

        let hits = s.search("um needle absentword", 5, true).unwrap();
        assert_eq!(hits.len(), 1);
        assert!(
            hits[0].snippet.contains("«Needle»"),
            "snippet must anchor on the matched token (case-insensitive), got: {}",
            hits[0].snippet
        );
    }

    #[test]
    fn superseded_files_excluded_from_search() {
        let mut s = BM25Store::open_in_memory_with(0.01, 0.3, true).unwrap();
        s.upsert("old.md", 100, 50, "unique old content here", None)
            .unwrap();
        s.upsert("new.md", 200, 50, "unique new content here", None)
            .unwrap();

        // Both visible before superseding.
        let hits = s.search("unique", 10, true).unwrap();
        assert_eq!(hits.len(), 2);

        // Supersede old file.
        s.supersede("old.md", "new-id").unwrap();

        // Only new file visible in search.
        let hits = s.search("unique", 10, true).unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].path, "new.md");
    }

    #[test]
    fn agent_scope_isolated_only_returns_own_memories() {
        let mut s = BM25Store::open_in_memory().unwrap();
        s.upsert(
            "a/own.md",
            100,
            10,
            "agent alpha owns this note",
            Some("alpha"),
        )
        .unwrap();
        s.upsert(
            "a/shared.md",
            100,
            10,
            "agent alpha note tagged alpha",
            Some("alpha"),
        )
        .unwrap();
        s.upsert(
            "b/other.md",
            100,
            10,
            "agent beta owns this note",
            Some("beta"),
        )
        .unwrap();
        s.upsert("u/legacy.md", 100, 10, "agent alpha legacy note", None)
            .unwrap();

        // isolated:alpha sees ONLY alpha's own — not beta, not legacy.
        let hits = s
            .search_scoped("agent alpha", 10, true, Some("isolated:alpha"), None)
            .unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(paths.len(), 2, "isolated:alpha should see 2 own memories");
        assert!(paths.iter().all(|p| p.starts_with("a/")));

        // filter:alpha sees alpha's own + unscoped (NULL) — legacy included,
        // but never beta's.
        let hits = s
            .search_scoped("agent alpha", 10, true, Some("filter:alpha"), None)
            .unwrap();
        let paths: Vec<&str> = hits.iter().map(|h| h.path.as_str()).collect();
        assert!(paths.contains(&"u/legacy.md"));
        assert!(!paths.iter().any(|p| p.starts_with("b/")));
    }

    #[test]
    fn agent_scope_rejects_malformed_overrides_before_search() {
        let mut s = BM25Store::open_in_memory().unwrap();
        for id in ["alpha", "beta"] {
            s.upsert(id, 0, 0, "private 花名", Some(id)).unwrap();
        }
        for bad in [
            "isolated",
            "filter",
            "ISOLATED:alpha",
            "Isolated:alpha",
            "FILTER:alpha",
            "islated:alpha",
            "shared:alpha",
            "SHARED",
            "Shared",
            " isolated:alpha",
            " shared",
            "shared ",
            "filter:a\tb",
            "isolated:a\u{7f}b",
        ] {
            // MATCH, short-token LIKE, and a query that sanitizes to nothing.
            for query in ["private", "花名", "!!!"] {
                let result = s.search_scoped(query, 5, true, Some(bad), None);
                assert!(
                    matches!(&result, Err(MemoryError::InvalidArgument(msg)) if msg.contains("agent_scope")),
                    "{bad:?} for {query:?}: {result:?}"
                );
            }
        }
    }

    #[test]
    fn agent_scope_distinguishes_empty_scope_from_empty_id() {
        let mut s = BM25Store::open_in_memory().unwrap();
        for (path, id) in [
            ("empty", Some("")),
            ("legacy", None),
            ("team", Some("team:alpha")),
            ("other", Some("beta")),
        ] {
            s.upsert(path, 0, 0, "private 花名", id).unwrap();
        }
        for query in ["private", "花名"] {
            let paths = |scope| {
                let mut paths: Vec<_> = s
                    .search_scoped(query, 10, true, scope, None)
                    .unwrap()
                    .into_iter()
                    .map(|hit| hit.path)
                    .collect();
                paths.sort();
                paths
            };
            assert_eq!(paths(None).len(), 4);
            assert_eq!(paths(Some("shared")), paths(None));
            assert_eq!(paths(Some("isolated:")), ["empty"]);
            assert_eq!(paths(Some("filter:")), ["empty", "legacy"]);
            assert_eq!(paths(Some("isolated:team:alpha")), ["team"]);
            assert!(paths(Some("isolated:beta ")).is_empty());
            assert!(matches!(
                s.search_scoped(query, 10, true, Some(""), None),
                Err(MemoryError::InvalidArgument(_))
            ));
        }
    }

    #[test]
    fn agent_scope_rejects_invalid_agent_id() {
        let s = BM25Store::open_in_memory().unwrap();
        // SQL-meta chars and path separators must be refused, not silently
        // widened to shared mode.
        for bad in ["isolated:foo'bar", "filter:a;b", "isolated:with/slash"] {
            let err = s
                .search_scoped("agent alpha", 10, true, Some(bad), None)
                .unwrap_err();
            assert!(
                matches!(err, MemoryError::InvalidArgument(_)),
                "expected InvalidArgument for {bad:?}, got {err:?}"
            );
        }
    }

    /// Open an on-disk store whose db sits at `<tmp>/.anolisa/index/bm25.db`,
    /// so `supersede` derives `mount_root = <tmp>` exactly as in production.
    fn open_store_at_mount(tmp: &Path) -> Result<BM25Store> {
        // Canonicalize so `mount_root` is comparable with the canonicalized
        // file paths `supersede()` checks: a symlinked TMPDIR (macOS
        // /var/folders, or any container with a linked /tmp) otherwise
        // fails the containment guard and the tests break.
        let root = tmp.canonicalize().unwrap();
        let db_path = root.join(".anolisa").join("index").join("bm25.db");
        std::fs::create_dir_all(db_path.parent().unwrap()).unwrap();
        BM25Store::open_for_test(&db_path)
    }

    #[test]
    fn supersede_leaves_frontmatter_less_file_untouched() {
        // Regression: the marker search used the first `---\n` anywhere in
        // the file, so a `mem_write` note without frontmatter whose body
        // uses `---` separators got `superseded_by:` spliced into its body.
        // Calls the helper directly: going through `supersede()` would tie
        // the assertion to the mount-root canonicalization guard, and the
        // file-untouched outcome would also hold if supersede() never
        // reached the helper.
        let note = tempfile::NamedTempFile::new().unwrap();
        let original = "# Deploy checklist\n\nsteps\n\n---\n\nrollback\n\n---\n\nend\n";
        std::fs::write(note.path(), original).unwrap();
        add_superseded_frontmatter(note.path(), "01HNEWFACT").unwrap();
        assert_eq!(
            std::fs::read_to_string(note.path()).unwrap(),
            original,
            "frontmatter-less note must not be modified"
        );
    }

    #[test]
    fn supersede_marks_frontmatter_file_inside_frontmatter() {
        let tmp = tempfile::tempdir().unwrap();
        let note = tmp.path().join("facts").join("lesson").join("x.md");
        std::fs::create_dir_all(note.parent().unwrap()).unwrap();
        let original = "---\nid: abc\ntitle: t\n---\n\nbody text\n";
        std::fs::write(&note, original).unwrap();

        let mut s = open_store_at_mount(tmp.path()).unwrap();
        s.upsert("facts/lesson/x.md", 0, 10, original, None)
            .unwrap();
        s.supersede("facts/lesson/x.md", "01HNEWFACT").unwrap();

        let after = std::fs::read_to_string(&note).unwrap();
        // Marker present, and inside the frontmatter block — before the
        // closing fence, not in the body.
        let marker = after.find("superseded_by: 01HNEWFACT").unwrap();
        let closing = after[4..].find("\n---").unwrap() + 4;
        assert!(
            marker < closing,
            "marker must stay inside frontmatter: {after:?}"
        );
        // Body content is preserved verbatim after the closing fence.
        assert!(after.ends_with("---\n\nbody text\n"));
    }

    #[test]
    fn supersede_ignores_superseded_by_mention_in_body() {
        // The "already superseded" short-circuit must look at the
        // frontmatter only; a body that merely mentions the key still
        // gets marked.
        let tmp = tempfile::tempdir().unwrap();
        let note = tmp.path().join("facts").join("lesson").join("y.md");
        std::fs::create_dir_all(note.parent().unwrap()).unwrap();
        let original = "---\nid: abc\n---\n\nnotes about superseded_by: semantics\n";
        std::fs::write(&note, original).unwrap();

        let mut s = open_store_at_mount(tmp.path()).unwrap();
        s.upsert("facts/lesson/y.md", 0, 10, original, None)
            .unwrap();
        s.supersede("facts/lesson/y.md", "01HNEWFACT").unwrap();

        let after = std::fs::read_to_string(&note).unwrap();
        assert!(after.contains("superseded_by: 01HNEWFACT"));
        assert!(after.contains("notes about superseded_by: semantics"));
    }

    #[test]
    fn supersede_skips_unclosed_frontmatter() {
        // A file that starts with `---\n` but never closes the block has
        // no frontmatter region to anchor the marker in — leave it alone.
        // Direct helper call for the same reason as the frontmatter-less
        // case above; the closed-fence tests keep the end-to-end path
        // through supersede() covered.
        let note = tempfile::NamedTempFile::new().unwrap();
        let original = "---\nlooks like frontmatter but never closes\n";
        std::fs::write(note.path(), original).unwrap();
        add_superseded_frontmatter(note.path(), "01HNEWFACT").unwrap();

        assert_eq!(
            std::fs::read_to_string(note.path()).unwrap(),
            original,
            "unclosed frontmatter must not be modified"
        );
    }

    #[test]
    fn superseded_paths_returns_only_superseded_rows() {
        let tmp = tempfile::tempdir().unwrap();
        let old_note = tmp.path().join("facts").join("promoted").join("old.md");
        let cur_note = tmp.path().join("facts").join("promoted").join("cur.md");
        std::fs::create_dir_all(old_note.parent().unwrap()).unwrap();
        std::fs::write(&old_note, "Old fact without frontmatter.\n").unwrap();
        std::fs::write(&cur_note, "Current fact.\n").unwrap();

        let mut s = open_store_at_mount(tmp.path()).unwrap();
        s.upsert("facts/promoted/old.md", 0, 10, "old", None)
            .unwrap();
        s.upsert("facts/promoted/cur.md", 0, 10, "cur", None)
            .unwrap();
        s.supersede("facts/promoted/old.md", "01HNEWFACT").unwrap();

        let superseded = s.superseded_paths().unwrap();
        assert!(superseded.contains("facts/promoted/old.md"));
        assert!(!superseded.contains("facts/promoted/cur.md"));
        assert_eq!(superseded.len(), 1);
    }
}
