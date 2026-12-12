//! Session and trace query methods for GenAI SQLite store.

use rusqlite::params;

use super::{GenAISqliteStore, billed_input_col};

// ─── Query result types ────────────────────────────────────────────────────────

/// Summary of a single gen_ai.session_id within a time window
#[derive(Debug, serde::Serialize)]
pub struct SessionSummary {
    pub session_id: String,
    pub conversation_count: i64,
    pub first_seen_ns: i64,
    pub last_seen_ns: i64,
    pub total_input_tokens: i64,
    pub total_output_tokens: i64,
    pub model: Option<String>,
    pub agent_name: Option<String>,
    /// Earliest user query in the window (≤ 200 chars, best-effort)
    pub first_user_query: Option<String>,
    /// Latest user query in the window (≤ 200 chars, best-effort)
    pub last_user_query: Option<String>,
}

/// Session summary for the Token Savings page
#[derive(Debug, serde::Serialize)]
pub struct SavingsSessionSummary {
    pub session_id: String,
    pub agent_name: Option<String>,
    pub total_input_tokens: i64,
    pub total_output_tokens: i64,
    pub request_count: i64,
}

/// Turn info for a tool_call_id, including which session it belongs to.
#[derive(Debug, Clone)]
pub struct ToolCallTurnInfo {
    pub turn_index: usize,
    pub session_id: String,
    /// Start of the parent LLM call. Callers that query a sub-window of the
    /// session need it to restrict turn indices to that window.
    pub start_timestamp_ns: i64,
}

/// Summary of a single conversation (user query) within a session
#[derive(Debug, serde::Serialize)]
pub struct TraceSummary {
    pub conversation_id: String,
    pub call_count: i64,
    pub total_input_tokens: i64,
    pub total_output_tokens: i64,
    pub start_ns: i64,
    pub end_ns: Option<i64>,
    pub model: Option<String>,
    /// The first user_query string recorded in this conversation (best-effort)
    pub user_query: Option<String>,
}

/// Read-only copies skip migrations. Only fixed SQL fragments selected by this
/// probe enter queries; a missing table still errors when the query is prepared.
struct EventColumns(std::collections::HashSet<String>);

impl EventColumns {
    fn read(conn: &rusqlite::Connection) -> rusqlite::Result<Self> {
        let mut stmt = conn.prepare("PRAGMA table_info(genai_events)")?;
        stmt.query_map([], |r| Ok(r.get::<_, String>(1)?.to_ascii_lowercase()))?
            .collect::<rusqlite::Result<_>>()
            .map(Self)
    }

    fn has(&self, name: &str) -> bool {
        self.0.contains(name)
    }

    fn or_null(&self, name: &'static str) -> &'static str {
        if self.has(name) { name } else { "NULL" }
    }

    fn start_ts(&self) -> &'static str {
        if self.has("start_timestamp_ns") {
            "start_timestamp_ns"
        } else {
            "timestamp_ns"
        }
    }

    fn end_ts(&self) -> String {
        if self.has("end_timestamp_ns") {
            "end_timestamp_ns".into()
        } else if self.has("duration_ns") {
            format!(
                "CASE WHEN duration_ns IS NOT NULL THEN {} + duration_ns END",
                self.start_ts()
            )
        } else {
            "NULL".into()
        }
    }

    fn billed_input(&self) -> String {
        let base = "COALESCE(input_tokens, 0)";
        if !self.has("provider")
            || !(self.has("cache_creation_tokens") || self.has("cache_read_tokens"))
        {
            return base.into();
        }
        if self.has("input_tokens_includes_cache")
            && self.has("cache_creation_tokens")
            && self.has("cache_read_tokens")
        {
            return billed_input_col!().into();
        }
        let creation = self.or_null("cache_creation_tokens");
        let read = self.or_null("cache_read_tokens");
        let flag = self.or_null("input_tokens_includes_cache");
        format!(
            "{base} + CASE WHEN {flag} = 1 THEN 0 WHEN LOWER(COALESCE(provider, '')) = 'anthropic' THEN COALESCE({creation}, 0) + COALESCE({read}, 0) ELSE 0 END"
        )
    }

    fn agent_parts(&self) -> (&'static str, &'static str) {
        (self.or_null("agent_name"), self.or_null("process_name"))
    }

    fn recap_pred(&self, qualifier: &str) -> String {
        if self.has("user_query") {
            format!(
                "({qualifier}call_kind = 'recap' AND COALESCE({qualifier}user_query, '') NOT LIKE 'Summarize only grounded work into the supplied JSON schema%')"
            )
        } else {
            format!("{qualifier}call_kind = 'recap'")
        }
    }
}

impl GenAISqliteStore {
    // ─── Query methods ───────────────────────────────────────────────────────

    /// List all sessions within a nanosecond timestamp range.
    ///
    /// With `include_auxiliary=false` (the default for /api/sessions), recap
    /// calls may still *form* a session (recap-only sessions surface with zero
    /// tokens, #7271) but do not contribute tokens or conversation counts;
    /// query previews and model/agent aggregates fall back to recap rows only
    /// when the session has no main rows. Analyzer-only (cosh-ng background,
    /// #2750) and web_search-only sessions stay hidden. Note the sibling
    /// `list_traces_by_session` uses the same flag for trace visibility only —
    /// billing there is unfiltered.
    pub fn list_sessions(
        &self,
        start_ns: i64,
        end_ns: i64,
        include_auxiliary: bool,
    ) -> Result<Vec<SessionSummary>, Box<dyn std::error::Error>> {
        let conn = self.conn.lock().unwrap_or_else(|e| e.into_inner());
        let cols = EventColumns::read(&conn)?;
        let include_auxiliary = include_auxiliary || !cols.has("call_kind");
        let start_ts = cols.start_ts();
        let billed_input = cols.billed_input();
        let (agent, process) = cols.agent_parts();
        // Session-formation predicate. Recap rows are allowed to *form* a
        // session (#7271): a qwen CLI headless call whose main LLM call was
        // missed by the capture path leaves only its follow-up managed-memory
        // recap row; excluding recap entirely made such a user session
        // permanently invisible in /api/sessions. The cosh-ng background
        // analyzer is classified as its own 'analyzer' kind (#2750, #7271) so
        // analyzer-only background sessions stay hidden; web_search-only
        // sessions stay hidden too.
        let call_kind_filter = if include_auxiliary {
            String::new()
        } else {
            format!(
                " AND (call_kind = 'main' OR call_kind IS NULL OR {})",
                cols.recap_pred("")
            )
        };
        // Numbers stay billed on main calls only so existing sessions' token
        // totals and conversation counts are unchanged; a recap-only session
        // surfaces with zero tokens.
        let aux_guard = if include_auxiliary {
            ""
        } else {
            "CASE WHEN (call_kind = 'main' OR call_kind IS NULL) THEN "
        };
        let aux_guard_close = if include_auxiliary { "" } else { " ELSE 0 END" };
        // Text aggregates guard with a NULL else (MAX skips NULLs); recap-only
        // sessions fall back to their recap rows via COALESCE so the required
        // last_seen_ns stays non-NULL. With include_auxiliary the guard is
        // empty and COALESCE(x, x) is a no-op.
        let text_aux_guard = if include_auxiliary {
            ""
        } else {
            "CASE WHEN (call_kind = 'main' OR call_kind IS NULL) THEN "
        };
        let text_aux_end = if include_auxiliary { "" } else { " END" };
        let conversation = cols.or_null("conversation_id");
        // Nullable-text fallbacks must only kick in when the session has no
        // main rows at all (#7271 review): if main rows exist but carry NULL
        // model/agent_name, falling back to a recap row would change what
        // pre-#7271 queries returned.
        // "The session has a main row" must be evaluated over the whole
        // session, not over the rows that survived the time-window filter.
        // The preview subqueries below already use the session-wide check, so
        // a windowed aggregate here reported recap model/agent for a session
        // whose main rows simply fell outside the requested window.
        let has_main = if include_auxiliary {
            ""
        } else {
            "EXISTS (SELECT 1 FROM genai_events gm \
             WHERE gm.session_id = g1.session_id \
               AND gm.event_type = 'llm_call' \
               AND (gm.call_kind = 'main' OR gm.call_kind IS NULL))"
        };
        let model = cols.or_null("model");
        let preferred_max = |column: &str| {
            if include_auxiliary {
                format!("MAX({column})")
            } else {
                format!(
                    "CASE WHEN {has_main} THEN MAX({text_aux_guard}{column}{text_aux_end}) ELSE MAX({column}) END"
                )
            }
        };
        let model_expr = preferred_max(model);
        let agent_max = preferred_max(&format!("NULLIF(TRIM({agent}), '')"));
        let process_max = preferred_max(&format!("NULLIF(TRIM({process}), '')"));
        // Same filter for the correlated user-query subqueries (g2-qualified).
        // Recap rows become visible when the session has no main rows, so a
        // recap-only session's preview is inspectable instead of NULL (#7271
        // review P1); mixed sessions keep main-only previews.
        let sub_call_kind_filter = if include_auxiliary {
            String::new()
        } else {
            format!(
                " AND ((g2.call_kind = 'main' OR g2.call_kind IS NULL) OR ({} \
                 AND NOT EXISTS (SELECT 1 FROM genai_events gm WHERE gm.session_id = g1.session_id \
                 AND gm.event_type = 'llm_call' AND (gm.call_kind = 'main' OR gm.call_kind IS NULL))))",
                cols.recap_pred("g2.")
            )
        };
        let preview = |order: &str| {
            if !cols.has("user_query") {
                return "NULL".to_string();
            }
            format!(
                "(SELECT substr(g2.user_query, 1, 200) FROM genai_events g2
                      WHERE g2.session_id = g1.session_id AND g2.event_type = 'llm_call'
                        AND g2.user_query IS NOT NULL AND g2.user_query != ''
                        AND g2.{start_ts} BETWEEN ?1 AND ?2{sub_call_kind_filter}
                      ORDER BY g2.{start_ts} {order} LIMIT 1)"
            )
        };
        let sql = format!(
            "SELECT session_id,
                    COUNT(DISTINCT {text_aux_guard}{conversation}{text_aux_end}),
                    COALESCE(MIN({text_aux_guard}{start_ts}{text_aux_end}), MIN({start_ts})),
                    COALESCE(MAX({text_aux_guard}{start_ts}{text_aux_end}), MAX({start_ts})) AS last_seen_ns,
                    COALESCE(SUM({aux_guard}{billed_input}{aux_guard_close}), 0),
                    COALESCE(SUM({aux_guard}output_tokens{aux_guard_close}), 0),
                    {model_expr}, COALESCE({agent_max}, {process_max}),
                    {} AS first_user_query, {} AS last_user_query
             FROM genai_events g1
             WHERE event_type = 'llm_call' AND session_id IS NOT NULL
               AND {start_ts} BETWEEN ?1 AND ?2{call_kind_filter}
             GROUP BY session_id ORDER BY last_seen_ns DESC", preview("ASC"), preview("DESC")
        );
        let mut stmt = conn.prepare(&sql)?;
        let rows = stmt.query_map(params![start_ns, end_ns], |row| {
            Ok(SessionSummary {
                session_id: row.get(0)?,
                conversation_count: row.get(1)?,
                first_seen_ns: row.get(2)?,
                last_seen_ns: row.get(3)?,
                total_input_tokens: row.get(4)?,
                total_output_tokens: row.get(5)?,
                model: row.get(6)?,
                agent_name: row.get(7)?,
                first_user_query: row.get(8)?,
                last_user_query: row.get(9)?,
            })
        })?;
        let mut result = Vec::new();
        for row in rows {
            result.push(row?);
        }
        Ok(result)
    }

    /// List sessions for the Token Savings page.
    ///
    /// Independent from `list_sessions()` to avoid affecting existing functionality.
    /// Supports optional agent_name filtering directly in SQL.
    pub fn list_sessions_for_savings(
        &self,
        start_ns: i64,
        end_ns: i64,
        agent_name: Option<&str>,
    ) -> Result<Vec<SavingsSessionSummary>, Box<dyn std::error::Error>> {
        let conn = self.conn.lock().unwrap_or_else(|e| e.into_inner());

        let cols = EventColumns::read(&conn)?;
        let (agent, process) = cols.agent_parts();
        let start_ts = cols.start_ts();
        let agent_filter = if agent_name.is_some() {
            format!(
                " AND COALESCE(NULLIF(TRIM({agent}), ''), NULLIF(TRIM({process}), '')) = ?3 COLLATE NOCASE"
            )
        } else {
            String::new()
        };
        let sql = format!(
            "SELECT session_id,
                    COALESCE(MAX(NULLIF(TRIM({agent}), '')), MAX(NULLIF(TRIM({process}), ''))),
                    COALESCE(SUM({}), 0), COALESCE(SUM(output_tokens), 0), COUNT(*)
             FROM genai_events WHERE event_type = 'llm_call' AND session_id IS NOT NULL
               AND {start_ts} BETWEEN ?1 AND ?2{agent_filter}
             GROUP BY session_id ORDER BY MAX({start_ts}) DESC",
            cols.billed_input()
        );
        let mut stmt = conn.prepare(&sql)?;

        let map_row = |row: &rusqlite::Row| -> rusqlite::Result<SavingsSessionSummary> {
            Ok(SavingsSessionSummary {
                session_id: row.get(0)?,
                agent_name: row.get(1)?,
                total_input_tokens: row.get(2)?,
                total_output_tokens: row.get(3)?,
                request_count: row.get(4)?,
            })
        };

        let rows = if let Some(name) = agent_name {
            stmt.query_map(params![start_ns, end_ns, name], map_row)?
        } else {
            stmt.query_map(params![start_ns, end_ns], map_row)?
        };

        let mut result = Vec::new();
        for row in rows {
            result.push(row?);
        }
        Ok(result)
    }

    /// Query a single session's savings summary by `session_id`.
    ///
    /// Unlike `list_sessions_for_savings` which scans a time range,
    /// this targets the index on `session_id` directly — O(1) lookup.
    pub fn get_session_for_savings(
        &self,
        session_id: &str,
    ) -> Result<Option<SavingsSessionSummary>, Box<dyn std::error::Error>> {
        let conn = self.conn.lock().unwrap_or_else(|e| e.into_inner());

        let cols = EventColumns::read(&conn)?;
        let (agent, process) = cols.agent_parts();
        let sql = format!(
            "SELECT session_id,
                    COALESCE(MAX(NULLIF(TRIM({agent}), '')), MAX(NULLIF(TRIM({process}), ''))),
                    COALESCE(SUM({}), 0), COALESCE(SUM(output_tokens), 0), COUNT(*)
             FROM genai_events WHERE event_type = 'llm_call' AND session_id = ?1
             GROUP BY session_id",
            cols.billed_input()
        );
        let mut stmt = conn.prepare(&sql)?;
        let mut rows = stmt.query_map(rusqlite::params![session_id], |row| {
            Ok(SavingsSessionSummary {
                session_id: row.get(0)?,
                agent_name: row.get(1)?,
                total_input_tokens: row.get(2)?,
                total_output_tokens: row.get(3)?,
                request_count: row.get(4)?,
            })
        })?;

        match rows.next() {
            Some(Ok(summary)) => Ok(Some(summary)),
            Some(Err(e)) => Err(Box::new(e)),
            None => Ok(None),
        }
    }

    /// Get the turn index (1-based) for each llm_call in a session.
    ///
    /// Returns a map from `call_id` to its position in the time-ordered
    /// sequence of LLM calls within the session.
    pub fn get_call_turn_indices(
        &self,
        session_ids: &[&str],
    ) -> Result<std::collections::HashMap<String, usize>, Box<dyn std::error::Error>> {
        let conn = self.conn.lock().unwrap_or_else(|e| e.into_inner());
        let cols = EventColumns::read(&conn)?;
        let call_id_col = cols.or_null("call_id");
        let start_ts = cols.start_ts();
        let sql = format!(
            "SELECT {call_id_col} FROM genai_events \
             WHERE event_type = 'llm_call' AND session_id = ?1 \
             ORDER BY {start_ts} ASC"
        );
        let mut stmt = conn.prepare(&sql)?;
        let mut result = std::collections::HashMap::new();

        for sid in session_ids {
            let rows = stmt.query_map(params![sid], |row| {
                // `call_id` is nullable in the schema; a NULL (only producible
                // by a foreign writer) must not error the whole map.
                let call_id: Option<String> = row.get(0)?;
                Ok(call_id)
            })?;

            // Turn numbers count mapped calls, not scanned rows: a skipped
            // NULL row must not consume a turn.
            let mut turn = 0usize;
            for row in rows {
                let call_id = row?;
                // A malformed row with a NULL call_id has no key to map, so
                // skip it instead of failing the turn lookup — same guard as
                // `get_tool_call_turn_indices` below.
                let Some(call_id) = call_id else { continue };
                turn += 1;
                // 1-based turn index
                result.insert(call_id, turn);
            }
        }

        Ok(result)
    }

    /// Build a mapping from `tool_call_id` to the turn index, session and
    /// start timestamp of the LLM call that issued it.
    ///
    /// Reads the `tool_call_ids` JSON array column from `genai_events` and
    /// expands it so that each individual tool_call_id maps to its parent LLM
    /// call's turn index (1-based) and session_id.
    pub fn get_tool_call_turn_indices(
        &self,
        session_ids: &[&str],
    ) -> Result<std::collections::HashMap<String, ToolCallTurnInfo>, Box<dyn std::error::Error>>
    {
        let conn = self.conn.lock().unwrap_or_else(|e| e.into_inner());
        let cols = EventColumns::read(&conn)?;
        let call_id_col = cols.or_null("call_id");
        let tool_ids_col = cols.or_null("tool_call_ids");
        let start_ts = cols.start_ts();
        let sql = format!(
            "SELECT {call_id_col}, {tool_ids_col}, {start_ts} FROM genai_events \
             WHERE event_type = 'llm_call' AND session_id = ?1 \
             ORDER BY {start_ts} ASC"
        );
        let mut stmt = conn.prepare(&sql)?;
        let mut result = std::collections::HashMap::new();

        for sid in session_ids {
            let rows = stmt.query_map(params![sid], |row| {
                // `call_id` is nullable in the schema; a NULL (only producible
                // by a foreign writer) must not error the whole map.
                let call_id: Option<String> = row.get(0)?;
                let tool_call_ids: Option<String> = row.get(1)?;
                let start_timestamp_ns: i64 = row.get(2)?;
                Ok((call_id, tool_call_ids, start_timestamp_ns))
            })?;

            let mut turn = 0usize;
            for row in rows {
                let (call_id, tool_call_ids_json, start_timestamp_ns) = row?;
                // A malformed row with a NULL call_id has no key to map, so
                // skip it instead of failing every session's turn lookup.
                let Some(call_id) = call_id else { continue };
                let tc_ids: Vec<String> = tool_call_ids_json
                    .as_deref()
                    .and_then(|json_str| serde_json::from_str::<Vec<String>>(json_str).ok())
                    .map(|ids| ids.into_iter().filter(|id| !id.is_empty()).collect())
                    .unwrap_or_default();
                if call_id.is_empty() && tc_ids.is_empty() {
                    continue;
                }
                turn += 1; // 1-based, and only mapped rows advance it
                let session_id = sid.to_string();

                // Also map the call_id itself (for backward compat with
                // stats.db that may still store call_id as tool_use_id),
                // skipping empty call_id values from malformed rows.
                if !call_id.is_empty() {
                    result.insert(
                        call_id,
                        ToolCallTurnInfo {
                            turn_index: turn,
                            session_id: session_id.clone(),
                            start_timestamp_ns,
                        },
                    );
                }

                // Expand each non-empty tool_call_id in the JSON array
                for tc_id in tc_ids {
                    result.insert(
                        tc_id,
                        ToolCallTurnInfo {
                            turn_index: turn,
                            session_id: session_id.clone(),
                            start_timestamp_ns,
                        },
                    );
                }
            }
        }

        Ok(result)
    }

    /// List all conversations under a given session, with aggregated token stats.
    ///
    /// If `start_ns`/`end_ns` are provided, only conversations whose
    /// `start_timestamp_ns` falls within the range are returned.
    pub fn list_traces_by_session(
        &self,
        session_id: &str,
        start_ns: Option<i64>,
        end_ns: Option<i64>,
        include_auxiliary: bool,
    ) -> Result<Vec<TraceSummary>, Box<dyn std::error::Error>> {
        let conn = self.conn.lock().unwrap_or_else(|e| e.into_inner());

        let cols = EventColumns::read(&conn)?;
        if !cols.has("conversation_id") {
            conn.prepare("SELECT 1 FROM genai_events WHERE 0")?;
            return Ok(Vec::new());
        }
        let start_ts = cols.start_ts();
        // Trace visibility mirrors the session predicate (#7271 review P1):
        // recap rows are visible when the session has no main rows, so a
        // recap-only session drill-down is inspectable instead of rendering
        // "no traces" while the ATIF event view shows content. Mixed sessions
        // keep main-only traces. `genai_events.session_id` correlates to the
        // outer driving table in both usage contexts (outer WHERE and the
        // correlated user_query subquery, whose FROM aliases the inner table
        // as g2).
        let call_kind_filter = if include_auxiliary || !cols.has("call_kind") {
            String::new()
        } else {
            format!(
                " AND ((call_kind = 'main' OR call_kind IS NULL) OR ({} \
                 AND NOT EXISTS (SELECT 1 FROM genai_events gm WHERE gm.session_id = genai_events.session_id \
                 AND gm.event_type = 'llm_call' AND (gm.call_kind = 'main' OR gm.call_kind IS NULL))))",
                cols.recap_pred("")
            )
        };

        let range = match (start_ns, end_ns) {
            (Some(_), Some(_)) => " BETWEEN ?2 AND ?3",
            (Some(_), None) => " >= ?2",
            (None, Some(_)) => " <= ?2",
            (None, None) => "",
        };
        let time_filter = |prefix: &str| {
            if range.is_empty() {
                String::new()
            } else {
                format!(" AND {prefix}{start_ts}{range}")
            }
        };
        let preview = if cols.has("user_query") {
            format!(
                "(SELECT g2.user_query FROM genai_events g2
                      WHERE g2.event_type = 'llm_call'
                        AND g2.conversation_id = genai_events.conversation_id
                        AND g2.user_query IS NOT NULL AND g2.user_query != ''
                        {}{call_kind_filter}
                      ORDER BY g2.{start_ts} ASC LIMIT 1)",
                time_filter("g2.")
            )
        } else {
            "NULL".into()
        };
        let sql = format!(
            "SELECT conversation_id, COUNT(*), COALESCE(SUM({}), 0), COALESCE(SUM(output_tokens), 0),
                    MIN({start_ts}) AS start_ns, MAX({}), MAX({}), {preview} AS user_query
             FROM genai_events WHERE event_type = 'llm_call' AND session_id = ?1
               AND conversation_id IS NOT NULL{}{call_kind_filter}
             GROUP BY conversation_id ORDER BY start_ns DESC",
            cols.billed_input(), cols.end_ts(), cols.or_null("model"), time_filter("")
        );
        let mut stmt = conn.prepare(&sql)?;

        // Helper to map a row to TraceSummary — avoids closure-type mismatch
        fn map_row(row: &rusqlite::Row) -> rusqlite::Result<TraceSummary> {
            let cid: String = row.get(0)?;
            Ok(TraceSummary {
                conversation_id: cid,
                call_count: row.get(1)?,
                total_input_tokens: row.get(2)?,
                total_output_tokens: row.get(3)?,
                start_ns: row.get(4)?,
                end_ns: row.get(5)?,
                model: row.get(6)?,
                user_query: row.get(7)?,
            })
        }

        let rows: Vec<TraceSummary> = match (start_ns, end_ns) {
            (Some(s), Some(e)) => stmt
                .query_map(params![session_id, s, e], map_row)?
                .collect::<Result<Vec<_>, _>>()?,
            (Some(s), None) => stmt
                .query_map(params![session_id, s], map_row)?
                .collect::<Result<Vec<_>, _>>()?,
            (None, Some(e)) => stmt
                .query_map(params![session_id, e], map_row)?
                .collect::<Result<Vec<_>, _>>()?,
            (None, None) => stmt
                .query_map(params![session_id], map_row)?
                .collect::<Result<Vec<_>, _>>()?,
        };

        Ok(rows)
    }

    /// List the distinct agent labels observed in the given time window,
    /// merging case variants of one agent into a single entry (the filter
    /// consumers pass to every other agent-scoped query, which all match
    /// case-insensitively). The reported spelling is the group's `MIN`, the
    /// same stable-spelling rule `get_agent_token_summary` uses.
    ///
    /// `include_auxiliary` mirrors the session-formation predicate: with
    /// `false`, an agent whose calls are all auxiliary (web_search, analyzer)
    /// is omitted, because `/api/sessions` does not show its sessions.
    pub fn list_agent_names(
        &self,
        start_ns: i64,
        end_ns: i64,
        include_auxiliary: bool,
    ) -> Result<Vec<String>, Box<dyn std::error::Error>> {
        let conn = self.conn.lock().unwrap_or_else(|e| e.into_inner());
        let cols = EventColumns::read(&conn)?;
        let (agent, process) = cols.agent_parts();
        let label = format!("COALESCE(NULLIF(TRIM({agent}), ''), NULLIF(TRIM({process}), ''))");
        let kind_filter = if include_auxiliary || !cols.has("call_kind") {
            String::new()
        } else {
            format!(
                " AND (call_kind = 'main' OR call_kind IS NULL OR {})",
                cols.recap_pred("")
            )
        };
        let mut stmt = conn.prepare(&format!(
            "SELECT MIN({label}) AS agent_name FROM genai_events
             WHERE event_type = 'llm_call' AND {label} IS NOT NULL
               AND {} BETWEEN ?1 AND ?2{kind_filter}
             GROUP BY {label} COLLATE NOCASE ORDER BY agent_name ASC",
            cols.start_ts()
        ))?;
        let rows = stmt.query_map(params![start_ns, end_ns], |row| row.get::<_, String>(0))?;
        let mut result = Vec::new();
        for row in rows {
            result.push(row?);
        }
        Ok(result)
    }

    /// Look up the real session_id from completed records for the same PID.
    /// Used in drain path to reconcile the response_id-based fallback session_id
    /// (`SHA256("session" + first_response_id)`) with the real agent UUID from
    /// ResponseSessionMapper.
    pub fn lookup_session_for_pid(
        &self,
        pid: i32,
    ) -> Result<Option<String>, Box<dyn std::error::Error>> {
        let conn = self.conn.lock().unwrap_or_else(|e| e.into_inner());
        let cols = EventColumns::read(&conn)?;
        let sid = cols.or_null("session_id");
        let pid_col = cols.or_null("pid");
        let completed = if cols.has("status") {
            " AND status = 'complete'"
        } else {
            ""
        };
        let result = conn.query_row(
            &format!(
                "SELECT {sid} FROM genai_events
             WHERE {pid_col} = ?1{completed} AND {sid} IS NOT NULL
             ORDER BY {} DESC LIMIT 1",
                cols.start_ts()
            ),
            params![pid],
            |row| row.get::<_, String>(0),
        );
        match result {
            Ok(sid) => Ok(Some(sid)),
            Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),
            Err(e) => Err(Box::new(e)),
        }
    }

    /// Update the session_id of a pending record after reconciliation.
    pub fn update_session_id(
        &self,
        call_id: &str,
        session_id: &str,
    ) -> Result<(), Box<dyn std::error::Error>> {
        let conn = self.conn.lock().unwrap_or_else(|e| e.into_inner());
        conn.execute(
            "UPDATE genai_events SET session_id = ?2 WHERE call_id = ?1",
            params![call_id, session_id],
        )?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn historical_session_queries() {
        for (extra_cols, extra_values, expected_input) in [
            ("", "", 7),
            (
                ", conversation_id TEXT, provider TEXT, cache_creation_tokens INTEGER,
                cache_read_tokens INTEGER",
                ", 'turn', 'Anthropic', 2, 11",
                20,
            ),
            (
                ", conversation_id TEXT, provider TEXT, cache_read_tokens INTEGER",
                ", 'turn', 'Anthropic', 11",
                18,
            ),
        ] {
            let file = tempfile::NamedTempFile::new().unwrap();
            let conn = rusqlite::Connection::open(file.path()).unwrap();
            conn.execute_batch(&format!(
                "CREATE TABLE genai_events(event_type TEXT, session_id TEXT, agent_name TEXT,
                   timestamp_ns INTEGER, duration_ns INTEGER, pid INTEGER,
                   input_tokens INTEGER, output_tokens INTEGER{extra_cols});
                 INSERT INTO genai_events VALUES ('llm_call', 'sess', 'Ada', 10, 5, 42, 7, 3{extra_values});"
            )).unwrap();
            let before = EventColumns::read(&conn).unwrap();
            let store = GenAISqliteStore::open_read_only_existing(file.path()).unwrap();
            let sessions = store.list_sessions(0, 20, false).unwrap();
            assert_eq!(sessions.len(), 1);
            let session = &sessions[0];
            assert_eq!((session.first_seen_ns, session.last_seen_ns), (10, 10));
            assert_eq!(
                (session.total_input_tokens, session.total_output_tokens),
                (expected_input, 3)
            );
            assert!(
                session.model.is_none()
                    && session.first_user_query.is_none()
                    && session.last_user_query.is_none()
            );
            assert_eq!(session.agent_name.as_deref(), Some("Ada"));
            for name in [None, Some("ADA")] {
                let savings = store.list_sessions_for_savings(0, 20, name).unwrap();
                assert_eq!(savings[0].total_input_tokens, expected_input);
            }
            assert_eq!(
                store
                    .get_session_for_savings("sess")
                    .unwrap()
                    .unwrap()
                    .total_input_tokens,
                expected_input
            );
            let traces = store
                .list_traces_by_session("sess", None, None, false)
                .unwrap();
            assert_eq!(
                session.conversation_count,
                i64::from(!extra_cols.is_empty())
            );
            assert_eq!(traces.len() as i64, session.conversation_count);
            if let Some(trace) = traces.first() {
                assert_eq!((trace.start_ns, trace.end_ns), (10, Some(15)));
                assert_eq!(trace.total_input_tokens, expected_input);
                assert!(trace.user_query.is_none());
            }
            assert_eq!(store.list_agent_names(0, 20, false).unwrap(), ["Ada"]);
            assert_eq!(
                store.lookup_session_for_pid(42).unwrap().as_deref(),
                Some("sess")
            );
            assert!(store.get_call_turn_indices(&["sess"]).unwrap().is_empty());
            assert!(
                store
                    .get_tool_call_turn_indices(&["sess"])
                    .unwrap()
                    .is_empty()
            );
            assert_eq!(before.0, EventColumns::read(&conn).unwrap().0);
        }
    }

    #[test]
    fn pre_v11_readonly_hides_analyzer_recap_rows() {
        let file = tempfile::NamedTempFile::new().unwrap();
        let conn = rusqlite::Connection::open(file.path()).unwrap();
        conn.execute_batch(
            "CREATE TABLE genai_events(event_type TEXT, call_id TEXT, session_id TEXT,
               conversation_id TEXT, agent_name TEXT, call_kind TEXT, user_query TEXT,
               start_timestamp_ns INTEGER, end_timestamp_ns INTEGER,
               input_tokens INTEGER, output_tokens INTEGER);
             INSERT INTO genai_events VALUES (
               'llm_call', 'c1', 'sess-analyzer', 'conv-1', 'cosh-ng', 'recap',
               'Summarize only grounded work into the supplied JSON schema: {}',
               10, 20, 0, 0);",
        )
        .unwrap();
        drop(conn);
        let store = GenAISqliteStore::open_read_only_existing(file.path()).unwrap();
        assert!(store.list_sessions(0, 30, false).unwrap().is_empty());
        assert!(
            store
                .list_traces_by_session("sess-analyzer", None, None, false)
                .unwrap()
                .is_empty()
        );
        assert!(store.list_agent_names(0, 30, false).unwrap().is_empty());
        assert_eq!(store.list_sessions(0, 30, true).unwrap().len(), 1);
    }

    #[test]
    fn missing_genai_events_errors() {
        let file = tempfile::NamedTempFile::new().unwrap();
        let store = GenAISqliteStore::open_read_only_existing(file.path()).unwrap();
        for err in [
            store.list_sessions(0, 20, false).unwrap_err(),
            store.list_sessions_for_savings(0, 20, None).unwrap_err(),
            store.get_session_for_savings("sess").unwrap_err(),
            store
                .list_traces_by_session("sess", None, None, false)
                .unwrap_err(),
            store.list_agent_names(0, 20, false).unwrap_err(),
            store.lookup_session_for_pid(42).unwrap_err(),
            store.get_call_turn_indices(&["sess"]).unwrap_err(),
            store.get_tool_call_turn_indices(&["sess"]).unwrap_err(),
        ] {
            assert_eq!(err.to_string(), "no such table: genai_events");
        }
    }
}
