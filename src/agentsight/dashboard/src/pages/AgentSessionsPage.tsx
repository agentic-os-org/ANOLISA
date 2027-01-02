import React, { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  fetchSessions,
  fetchTrajectories,
  fetchOptimizeConfig,
  semanticSearchSessions,
} from '../utils/apiClient';
import type { SemanticSearchResult } from '../utils/apiClient';
import { applySemanticRanking } from '../utils/semanticSearchFilter';
import { mergeSessions } from '../utils/sessionModel';
import type { MergedSession, SessionSource } from '../utils/sessionModel';
export { mergeSessions } from '../utils/sessionModel';
export type { MergedSession, SessionSource } from '../utils/sessionModel';
import { CopyButton } from '../components/CopyButton';
import { useI18n, useLocaleTag } from '../i18n';
import type { MessageKey } from '../i18n';

// ─── Helpers ──────────────────────────────────────────────────────────────────

export function timeAgo(
  t: (key: MessageKey, params?: Record<string, string | number>) => string,
  localeTag: string,
  ms: number | null,
): string {
  if (ms === null) return '-';
  const diff = Math.floor((Date.now() - ms) / 1000);
  if (diff < 60) return t('common.justNow');
  if (diff < 3600) return t('common.minutesAgo', { n: Math.floor(diff / 60) });
  if (diff < 86400) return t('common.hoursAgo', { n: Math.floor(diff / 3600) });
  if (diff < 604800) return t('as.daysAgo', { n: Math.floor(diff / 86400) });
  return new Date(ms).toLocaleDateString(localeTag);
}

function fmtTokens(n: number | null): string {
  if (n === null) return '-';
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
  return String(n);
}

const PAGE_SIZE = 15;

const TIME_PRESETS: { labelKey: MessageKey; ms: number }[] = [
  { labelKey: 'as.timePreset.last24h', ms: 24 * 3600 * 1000 },
  { labelKey: 'as.timePreset.last7d', ms: 7 * 24 * 3600 * 1000 },
  { labelKey: 'as.timePreset.last30d', ms: 30 * 24 * 3600 * 1000 },
];

const SOURCE_LABEL: Record<SessionSource, MessageKey> = { ebpf: 'as.source.ebpf', log: 'as.source.log' };

const SourceBadge: React.FC<{ sources?: SessionSource[] }> = ({ sources }) => {
  const { t } = useI18n();
  const sourceRows = Array.isArray(sources) ? sources : [];
  return (
    <span className="inline-flex gap-1">
      {sourceRows.map((s) => (
        <span
          key={s}
          className={`px-1.5 py-0.5 rounded text-xs font-medium ${
            s === 'ebpf' ? 'bg-blue-100 text-blue-700' : 'bg-emerald-100 text-emerald-700'
          }`}
        >
          {t(SOURCE_LABEL[s])}
        </span>
      ))}
    </span>
  );
};

// ─── Main Page ────────────────────────────────────────────────────────────────

export const AgentSessionsPage: React.FC = () => {
  const { t } = useI18n();
  const localeTag = useLocaleTag();
  const navigate = useNavigate();
  const [merged, setMerged] = useState<MergedSession[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [rangeMs, setRangeMs] = useState(7 * 24 * 3600 * 1000);
  const [sourceFilter, setSourceFilter] = useState<'all' | SessionSource>('all');
  const [agentFilter, setAgentFilter] = useState('all');
  const [search, setSearch] = useState('');
  const [semanticEnabled, setSemanticEnabled] = useState(false);
  const [semanticLoading, setSemanticLoading] = useState(false);
  const [semanticMatches, setSemanticMatches] = useState<Record<string, SemanticSearchResult>>({});
  const [semanticError, setSemanticError] = useState(false);
  const [page, setPage] = useState(1);
  const [autoRefresh, setAutoRefresh] = useState(false);
  // The ranking request sends search.trim(), so its identity is the trimmed
  // query: adding/removing surrounding whitespace must not re-run the effect
  // and discard a settled result or supersede a request still in flight.
  const semanticQuery = search.trim();
  // Filter changes re-issue `loadData` immediately and the 10 s auto-refresh
  // poll re-issues it on a timer, so responses can interleave; only the newest
  // request may write state, or a slow older response lands last and the table
  // shows the previous window's sessions (e.g. 24 h of data under the 30 d
  // preset) while the spinner is cleared early. Same pattern as
  // `loadRequestIdRef` on the agent-health and reuse-labels pages.
  const loadRequestIdRef = useRef(0);

  const loadData = useCallback(async () => {
    const requestId = ++loadRequestIdRef.current;
    setLoading(true);
    try {
      const endNs = Date.now() * 1_000_000;
      const startNs = endNs - rangeMs * 1_000_000;
      // Collected logs remain usable when the independent GenAI store fails.
      const [ebpf, logs] = await Promise.allSettled([
        fetchSessions(startNs, endNs),
        fetchTrajectories(1000, startNs, endNs),
      ]);
      if (requestId !== loadRequestIdRef.current) return;
      const next = mergeSessions(
        ebpf.status === 'fulfilled' ? ebpf.value : [],
        logs.status === 'fulfilled' ? logs.value : [],
      );
      setMerged(next);
      setAgentFilter((selected) => {
        if (selected === 'all') return selected;
        const key = selected.toLowerCase();
        const match = next.find((s) => s.agent_name?.toLowerCase() === key);
        // A failed source may still contain the selected agent.
        const complete = ebpf.status === 'fulfilled' && logs.status === 'fulfilled';
        return match?.agent_name ?? (complete ? 'all' : selected);
      });
      setError(ebpf.status === 'rejected' ? ebpf.reason?.message || t('as.fetchError') : null);
    } catch (e: any) {
      if (requestId === loadRequestIdRef.current) {
        setError(e.message || t('as.fetchError'));
      }
    } finally {
      if (requestId === loadRequestIdRef.current) {
        setLoading(false);
      }
    }
  }, [rangeMs, t]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  // Auto-refresh every 10s when enabled
  useEffect(() => {
    if (!autoRefresh) return;
    const interval = setInterval(loadData, 10_000);
    return () => clearInterval(interval);
  }, [autoRefresh, loadData]);

  // Semantic search is an optional enhancement; it only runs when the LLM is
  // configured in the optimization settings.
  useEffect(() => {
    fetchOptimizeConfig()
      .then((cfg) => setSemanticEnabled(Boolean(cfg.configured)))
      .catch(() => setSemanticEnabled(false));
  }, []);

  // Candidate pool shared by the debounce effect and the `filtered` memo:
  // sessions within the selected time range, source, and agent filters.
  // The API filters log collection by effective activity before its row cap.
  // Keep the client-side check as the final guard for merged live rows and a
  // clock moving between request construction and filtering.
  const base = useMemo(() => {
    const rangeStartMs = Date.now() - rangeMs;
    return merged.filter((s) => {
      if (s.last_active_ms !== null && s.last_active_ms < rangeStartMs) return false;
      const sources = Array.isArray(s.sources) ? s.sources : [];
      if (sourceFilter !== 'all' && !sources.includes(sourceFilter)) return false;
      if (
        agentFilter !== 'all' &&
        (s.agent_name ?? '').toLowerCase() !== agentFilter.toLowerCase()
      ) {
        return false;
      }
      return true;
    });
  }, [merged, rangeMs, sourceFilter, agentFilter]);

  // Debounce the LLM semantic search. Pure-LLM search: no client-side
  // substring fast path — every query goes through the backend ranking.
  //
  // The 10 s poll replaces `merged` (and thus `base`) with a fresh array even
  // when the payload is unchanged, so depending on `base` directly would
  // re-arm this effect on every poll and re-issue a paid request with an
  // identical body. Compare the fields sent for ranking: existing sessions
  // can acquire new message previews or project labels without changing ids.
  // Token/count-only updates keep the same key and do not repeat the search.
  const semanticCandidateKey = useMemo(
    () => JSON.stringify(base.slice(0, 50).map((s) => ({
      session_id: s.session_id,
      first_message: s.first_message,
      last_message: s.last_message,
      project: s.project,
    }))),
    [base],
  );

  useEffect(() => {
    if (!semanticQuery || !semanticEnabled) {
      setSemanticMatches({});
      setSemanticError(false);
      setSemanticLoading(false);
      return;
    }

    // Reset only when the ranking request changes. A filter can leave the
    // payload identical; clearing it separately would strand loading with
    // no replacement request. Changed candidates must lose their old ranking
    // immediately, including during the debounce window.
    setSemanticMatches({});
    setSemanticError(false);
    setSemanticLoading(true);

    let cancelled = false;
    const timer = setTimeout(() => {
      if (base.length <= 5) {
        setSemanticMatches({});
        setSemanticLoading(false);
        return;
      }

      const candidates = base.slice(0, 50).map((s) => ({
        session_id: s.session_id,
        first_message: s.first_message,
        last_message: s.last_message,
        project: s.project,
      }));

      setSemanticError(false);
      setSemanticLoading(true);
      semanticSearchSessions({ query: semanticQuery, candidates })
        .then((res) => {
          if (cancelled) return;
          const next: Record<string, SemanticSearchResult> = {};
          for (const r of res.results) {
            next[r.session_id] = {
              ...r,
              relevance: r.relevance === 'high' ? 'high' : 'medium',
            };
          }
          setSemanticMatches(next);
        })
        .catch(() => {
          if (cancelled) return;
          // A failed search is not an empty result: without this the table
          // reported "no matching sessions" for a backend that never answered.
          setSemanticMatches({});
          setSemanticError(true);
        })
        .finally(() => {
          if (!cancelled) setSemanticLoading(false);
        });
    }, 500);

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [semanticQuery, semanticEnabled, semanticCandidateKey]);

  // Reset to page 1 when filters change
  useEffect(() => {
    setPage(1);
  }, [sourceFilter, agentFilter, semanticQuery, rangeMs]);

  // Agent filter options, deduplicated case-insensitively: the eBPF side
  // reports "Qoder" while the log collector writes "qoder" — they are the
  // same agent. Keep the first-seen casing as the display label.
  const agentNames = useMemo(() => {
    const byLower = new Map<string, string>();
    merged.forEach((s) => {
      if (!s.agent_name) return;
      const key = s.agent_name.toLowerCase();
      if (!byLower.has(key)) byLower.set(key, s.agent_name);
    });
    // Keep a retained filter visible even when its source is unavailable.
    if (agentFilter !== 'all') byLower.set(agentFilter.toLowerCase(), agentFilter);
    return Array.from(byLower.values()).sort();
  }, [merged, agentFilter]);

  const filtered = useMemo(() => {
    return applySemanticRanking(
      base, search, semanticMatches, semanticLoading, semanticEnabled && !semanticError,
    );
  }, [base, search, semanticMatches, semanticLoading, semanticEnabled, semanticError]);

  const totalPages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  const safePage = Math.min(page, totalPages);
  const paged = filtered.slice((safePage - 1) * PAGE_SIZE, safePage * PAGE_SIZE);

  return (
    <div className="p-6 max-w-screen-xl mx-auto space-y-4">
      {/* ── Toolbar: total + time range + refresh ── */}
      <div className="bg-white rounded-xl shadow-sm border border-gray-200 p-4 flex flex-wrap items-center gap-4">
        <span className="text-sm text-gray-600">
          {t('as.totalSessions', { n: filtered.length })}
        </span>
        <div className="flex gap-2">
          {TIME_PRESETS.map(({ labelKey, ms }) => (
            <button
              key={labelKey}
              onClick={() => setRangeMs(ms)}
              className={`px-3 py-1.5 text-xs rounded-lg transition-colors ${
                rangeMs === ms
                  ? 'bg-blue-100 text-blue-700 font-medium'
                  : 'bg-gray-100 hover:bg-gray-200 text-gray-600'
              }`}
            >
              {t(labelKey)}
            </button>
          ))}
        </div>
        <div className="ml-auto flex items-center gap-3">
          <label className="flex items-center gap-1.5 text-xs text-gray-600">
            <input
              type="checkbox"
              checked={autoRefresh}
              onChange={(e) => setAutoRefresh(e.target.checked)}
            />
            {t('as.autoRefresh')}
          </label>
          <button
            onClick={loadData}
            disabled={loading}
            className="px-4 py-1.5 bg-blue-600 text-white rounded-lg text-sm font-medium hover:bg-blue-700 disabled:opacity-50 transition-colors"
          >
            {loading ? t('common.loading') : t('common.refresh')}
          </button>
        </div>
      </div>

      {/* ── Filters: source tabs + agent + search ── */}
      <div className="bg-white rounded-xl shadow-sm border border-gray-200 p-4 flex flex-wrap items-center gap-4">
        <div className="flex gap-1">
          {([
            { id: 'all', labelKey: 'as.filter.allSources' as MessageKey },
            { id: 'ebpf', labelKey: 'as.source.ebpf' as MessageKey },
            { id: 'log', labelKey: 'as.source.log' as MessageKey },
          ] as const).map(({ id, labelKey }) => (
            <button
              key={id}
              onClick={() => setSourceFilter(id)}
              className={`px-3 py-1.5 text-xs rounded-lg transition-colors ${
                sourceFilter === id
                  ? 'bg-blue-100 text-blue-700 font-medium'
                  : 'bg-gray-100 hover:bg-gray-200 text-gray-600'
              }`}
            >
              {t(labelKey)}
            </button>
          ))}
        </div>
        <select
          className="border border-gray-300 rounded-lg px-3 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-blue-400 min-w-[140px]"
          value={agentFilter}
          onChange={(e) => setAgentFilter(e.target.value)}
        >
          <option value="all">{t('common.allAgents')}</option>
          {agentNames.map((a) => (
            <option key={a} value={a}>{a}</option>
          ))}
        </select>
        <input
          type="text"
          placeholder={t('as.searchPlaceholder')}
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          className="flex-1 min-w-[220px] border border-gray-300 rounded-lg px-3 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-blue-400"
        />
        {semanticLoading && (
          <span className="text-xs text-blue-500 whitespace-nowrap">AI ...</span>
        )}
      </div>

      {error && (
        <div className="bg-red-50 border border-red-200 text-red-700 px-4 py-2 rounded text-sm">
          {error}
        </div>
      )}

      {search.trim() && filtered.length > 0 && (semanticError || !semanticEnabled) && (
        <div role="status" className="text-sm text-gray-500">
          {semanticError ? t('as.semanticSearchFailed') : t('as.semanticSearchUnavailable')}
        </div>
      )}

      {/* ── Session table ── */}
      <div className="bg-white rounded-xl shadow-sm border border-gray-200 overflow-hidden">
        {loading && merged.length === 0 ? (
          <div className="p-10 text-center text-gray-500 text-sm">{t('as.loadingSessions')}</div>
        ) : filtered.length === 0 ? (
          <div className="p-10 text-center text-gray-500 text-sm">
            {semanticLoading
              ? t('as.semanticSearching')
              : semanticError && search
              ? t('as.semanticSearchFailed')
              : search
              ? semanticEnabled
                ? t('as.noMatchingSessions')
                : t('as.semanticSearchUnavailable')
              : sourceFilter !== 'all' || agentFilter !== 'all'
                ? t('as.noMatchingSessions')
                : t('as.noSessionsInRange')}
          </div>
        ) : (
          <table className="w-full text-sm">
            <thead>
              <tr className="bg-gray-50 text-left text-xs text-gray-500 uppercase">
                <th className="px-4 py-3">{t('as.source')}</th>
                <th className="px-4 py-3">{t('common.agent')}</th>
                <th className="px-4 py-3">{t('as.project')}</th>
                <th className="px-4 py-3">{t('as.firstMessage')}</th>
                <th className="px-4 py-3">{t('as.lastMessage')}</th>
                <th className="px-4 py-3 text-right">{t('as.lastActive')}</th>
                <th className="px-4 py-3 text-center">{t('common.actions')}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-100">
              {paged.map((s) => (
                <tr
                  key={s.session_id}
                  className="hover:bg-gray-50 cursor-pointer transition-colors"
                  onClick={() => window.open(`#/atif?type=session&id=${encodeURIComponent(s.session_id)}`, '_blank')}
                  title={t('as.openInNewWindow')}
                >
                  <td className="px-4 py-3"><SourceBadge sources={s.sources} /></td>
                  <td className="px-4 py-3">
                    <div className="text-gray-800">{s.agent_name ?? '-'}</div>
                  </td>
                  <td className="px-4 py-3">
                    <div className="text-gray-700 max-w-[150px] truncate" title={s.project ?? ''}>
                      {s.project ?? '-'}
                    </div>
                    <div className="flex items-center gap-1">
                      <span className="font-mono text-xs text-gray-400 max-w-[150px] truncate" title={s.session_id}>
                        {s.session_id}
                      </span>
                      <CopyButton text={s.session_id} title={t('as.copySessionId')} />
                    </div>
                    {semanticMatches[s.session_id] && (
                      <span
                        className="inline-flex items-center gap-1 mt-1 px-1.5 py-0.5 bg-blue-50 text-blue-600 rounded text-xs font-medium"
                        title={semanticMatches[s.session_id].reason}
                      >
                        AI · {semanticMatches[s.session_id].relevance}
                      </span>
                    )}
                    {s.subagent_count > 0 && (
                      <span
                        className="inline-flex items-center gap-1 mt-1 px-1.5 py-0.5 bg-indigo-50 text-indigo-600 rounded text-xs font-medium"
                        title={t('as.subagentBadgeTitle', { n: s.subagent_count })}
                      >
                        🤖 {t('as.subagentCount', { n: s.subagent_count })}
                      </span>
                    )}
                  </td>
                  <td className="px-4 py-3 text-gray-600">
                    <div className="max-w-[260px] truncate" title={s.first_message ?? ''}>
                      {s.first_message ?? <span className="text-gray-300">-</span>}
                    </div>
                  </td>
                  <td className="px-4 py-3 text-gray-600">
                    <div className="max-w-[260px] truncate" title={s.last_message ?? ''}>
                      {s.last_message ?? <span className="text-gray-300">-</span>}
                    </div>
                  </td>
                  <td
                    className="px-4 py-3 text-right text-gray-600 whitespace-nowrap"
                    title={t('as.metricsTooltip', { count: s.count, inTokens: fmtTokens(s.input_tokens), outTokens: fmtTokens(s.output_tokens) })}
                  >
                    <span title={s.last_active_ms ? new Date(s.last_active_ms).toLocaleString(localeTag) : ''}>
                      {timeAgo(t, localeTag, s.last_active_ms)}
                    </span>
                  </td>
                  <td className="px-4 py-3 text-center" onClick={(e) => e.stopPropagation()}>
                    <button
                      onClick={() => navigate(`/optimization/${encodeURIComponent(s.session_id)}`)}
                      className="px-3 py-1 text-xs bg-blue-50 text-blue-700 border border-blue-200 rounded-lg hover:bg-blue-100 transition-colors"
                      title={t('as.runOptimizationTitle')}
                    >
                      {t('as.analyze')}
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      {/* ── Pagination ── */}
      {filtered.length > PAGE_SIZE && (
        <div className="flex items-center justify-between text-sm text-gray-600">
          <span>
            {t('as.paginationSummary', { total: filtered.length, cur: safePage, totalPages })}
          </span>
          <div className="flex gap-1">
            <button
              disabled={safePage <= 1}
              onClick={() => setPage(1)}
              className="px-2.5 py-1 rounded border border-gray-300 disabled:opacity-40 hover:bg-gray-100"
            >
              «
            </button>
            <button
              disabled={safePage <= 1}
              onClick={() => setPage((p) => Math.max(1, Math.min(p, totalPages) - 1))}
              className="px-2.5 py-1 rounded border border-gray-300 disabled:opacity-40 hover:bg-gray-100"
            >
              ‹
            </button>
            <button
              disabled={safePage >= totalPages}
              onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
              className="px-2.5 py-1 rounded border border-gray-300 disabled:opacity-40 hover:bg-gray-100"
            >
              ›
            </button>
            <button
              disabled={safePage >= totalPages}
              onClick={() => setPage(totalPages)}
              className="px-2.5 py-1 rounded border border-gray-300 disabled:opacity-40 hover:bg-gray-100"
            >
              »
            </button>
          </div>
        </div>
      )}
    </div>
  );
};
