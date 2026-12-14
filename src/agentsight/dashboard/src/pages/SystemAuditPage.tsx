import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { useI18n, useLocaleTag } from '../i18n';
import type { MessageKey } from '../i18n';
import { ContainmentDialog } from '../components/ContainmentDialog';
import { ContainmentLifecycleCard } from '../components/ContainmentLifecycleCard';
import { Pagination as PaginationNew } from '../components/Pagination';
import { effectiveBindingMode } from '../utils/enforcementMode';
import {
  fetchSecurityCase,
  fetchSecurityCases,
  fetchAuditEvents,
  fetchAuditSessions,
  fetchAuditSummary,
  fetchEnforcementBindings,
  reviewSecurityCase,
  type EnforcementBinding,
  type SecurityEventRecord,
  type SecurityEvidenceEvent,
  type SecurityRiskCase,
  type SecurityRiskCaseDetail,
  type SecurityReviewStatus,
  type SecuritySessionSummary,
  type SecuritySummary,
} from '../utils/apiClient';
import { translateRuleReason } from '../utils/ruleReason';

type AuditTab = 'overview' | 'sessions' | 'cases' | 'events';
const CASE_PAGE_SIZE = 20;
const SESSION_PAGE_SIZE = 20;
const EVENT_PAGE_SIZE = 50;

const tabs: Array<{ key: AuditTab; labelKey: MessageKey }> = [
  { key: 'overview', labelKey: 'audit.tab.overview' },
  { key: 'sessions', labelKey: 'audit.tab.sessions' },
  { key: 'cases', labelKey: 'audit.tab.cases' },
  { key: 'events', labelKey: 'audit.tab.events' },
];

const severityStyle: Record<SecurityRiskCase['severity'], string> = {
  low: 'bg-slate-100 text-slate-700',
  medium: 'bg-amber-100 text-amber-700',
  high: 'bg-orange-100 text-orange-700',
  critical: 'bg-red-100 text-red-700',
};

const statusLabel: Record<SecurityRiskCase['status'], MessageKey> = {
  open: 'audit.status.open',
  confirmed: 'audit.status.confirmed',
  false_positive: 'audit.status.falsePositive',
  accepted_risk: 'audit.status.acceptedRisk',
  resolved: 'audit.status.resolved',
};

// 处置动作二次确认文案
const reviewConfirmText: Record<'confirmed' | 'false_positive' | 'accepted_risk' | 'resolved', string> = {
  confirmed: '确认该案件为真实风险？确认后状态将标记为「已确认」。',
  false_positive: '确认将该案件标记为「误报」？',
  accepted_risk: '确认「接受风险」？接受后将不再提示处置。',
  resolved: '确认将该案件标记为「已处置」？',
};

const eventLabel: Record<string, MessageKey> = {
  file_action: 'audit.event.fileAction',
  taint_transition: 'audit.event.taintTransition',
  network_action: 'audit.event.networkAction',
  policy_decision: 'audit.event.policyDecision',
  enforcement_state: 'audit.event.enforcementState',
};

interface ProcessTreeNode {
  pid: number;
  ppid: number | null;
  labels: string[];
  children: ProcessTreeNode[];
  hasEvents: boolean;
}

// Reconstructs the pid -> ppid hierarchy for one case from its evidence events.
//
// Primary parent source: `identity.ppid`, captured by the enforcer on the real
// enforcement path. Fallback: when a real ppid is unavailable (e.g. mock/dev
// data or the source event whose ppid is intentionally omitted), parent edges
// are derived from taint *inheritance* events, where a child process inherits
// a label from its parent (source_pid -> target_pid). A process referenced only
// as a parent (no evidence of its own, or whose ppid is outside the set) becomes
// the tree entry (root).
function buildProcessTree(evidence: SecurityEvidenceEvent[]): {
  roots: ProcessTreeNode[];
  count: number;
} {
  const nodes = new Map<number, ProcessTreeNode>();
  const ensure = (pid: number): ProcessTreeNode => {
    let node = nodes.get(pid);
    if (!node) {
      node = { pid, ppid: null, labels: [], children: [], hasEvents: false };
      nodes.set(pid, node);
    }
    return node;
  };
  const labelSets = new Map<number, Set<string>>();
  const addLabel = (pid: number, label: string) => {
    const set = labelSets.get(pid) ?? new Set<string>();
    set.add(label.toUpperCase());
    labelSets.set(pid, set);
  };

  for (const item of evidence) {
    const pid = Number(item.identity.pid);
    if (!Number.isFinite(pid) || pid <= 0) continue;
    const node = ensure(pid);
    node.hasEvents = true;
    const rawPpid = item.identity.ppid;
    if (typeof rawPpid === 'number' && rawPpid > 0 && rawPpid !== pid && node.ppid === null) {
      node.ppid = rawPpid;
    }
    if (item.event_type === 'taint_transition') {
      const label = item.event.label;
      if (typeof label === 'string' && label.trim()) addLabel(pid, label.trim());
    }
  }

  // Fallback parent edges from taint inheritance when no real ppid was captured.
  for (const item of evidence) {
    if (item.event_type !== 'taint_transition') continue;
    if (String(item.event.transition ?? '') !== 'inherit') continue;
    const sourcePid = Number(item.event.source_pid);
    const targetPid = Number(item.event.target_pid);
    if (!Number.isFinite(sourcePid) || !Number.isFinite(targetPid)) continue;
    if (sourcePid <= 0 || targetPid <= 0 || sourcePid === targetPid) continue;
    const child = ensure(targetPid);
    if (child.ppid === null) child.ppid = sourcePid;
  }

  // Materialize referenced parents so the entry process appears even without
  // any evidence of its own.
  for (const node of Array.from(nodes.values())) {
    if (node.ppid !== null) ensure(node.ppid);
  }
  for (const [pid, set] of labelSets) {
    const node = nodes.get(pid);
    if (node) node.labels = Array.from(set);
  }

  // Historical evidence can reuse PIDs, forming cycles in this PID-only
  // projection even though each recorded relationship was valid at the time.
  // Break one display edge per cycle so every process remains reachable;
  // the original parent identities stay available in the raw evidence.
  const checked = new Set<number>();
  for (const start of nodes.values()) {
    const ancestors = new Set<number>();
    let node: ProcessTreeNode | undefined = start;
    while (node && !checked.has(node.pid)) {
      checked.add(node.pid);
      ancestors.add(node.pid);
      if (node.ppid !== null && ancestors.has(node.ppid)) {
        node.ppid = null;
        break;
      }
      node = node.ppid === null ? undefined : nodes.get(node.ppid);
    }
  }

  const roots: ProcessTreeNode[] = [];
  for (const node of nodes.values()) {
    if (node.ppid !== null && nodes.has(node.ppid) && node.ppid !== node.pid) {
      nodes.get(node.ppid)!.children.push(node);
    } else {
      roots.push(node);
    }
  }
  const sortNodes = (list: ProcessTreeNode[]) => {
    list.sort((left, right) => left.pid - right.pid);
    list.forEach((node) => sortNodes(node.children));
  };
  sortNodes(roots);
  return { roots, count: nodes.size };
}

function flattenProcessTree(
  nodes: ProcessTreeNode[],
  depth: number,
  out: Array<{ node: ProcessTreeNode; depth: number }>,
): void {
  for (const node of nodes) {
    out.push({ node, depth });
    flattenProcessTree(node.children, depth + 1, out);
  }
}

function formatTime(timestampNs: number, localeTag: string): string {
  if (!timestampNs) return '—';
  return new Intl.DateTimeFormat(localeTag, {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  }).format(timestampNs / 1_000_000);
}

function errorText(error: unknown, t: (key: MessageKey) => string): string {
  return error instanceof Error ? error.message : t('audit.error.loadFailed');
}

function decisionText(detail: SecurityRiskCaseDetail, t: (key: MessageKey) => string): string {
  const decision = detail.evidence.find((item) => item.event_type === 'policy_decision');
  const blocked = decision?.event.blocked === true || detail.blocked;
  return blocked ? t('audit.case.blocked') : t('audit.case.notBlocked');
}

function evidenceSummary(item: SecurityEvidenceEvent, t: (key: MessageKey) => string): string {
  switch (item.event_type) {
    case 'file_action':
      return String(item.event.path ?? item.event.operation ?? t('audit.evidence.fileFallback'));
    case 'taint_transition':
      return `${String(item.event.label ?? 'SENSITIVE')} · ${String(item.event.transition ?? 'add')}`;
    case 'network_action':
      return String(item.event.destination ?? t('audit.evidence.networkFallback'));
    case 'policy_decision':
      return String(item.event.reason ?? item.event.mode ?? t('audit.evidence.policyFallback'));
    default:
      return String(item.event.message ?? t('audit.evidence.systemEventFallback'));
  }
}

function containmentEligible(riskCase: SecurityRiskCase): boolean {
  return (riskCase.severity === 'high' || riskCase.severity === 'critical')
    && riskCase.status !== 'false_positive'
    && riskCase.status !== 'accepted_risk'
    && riskCase.status !== 'resolved';
}

// Every list on this page renders its pager only while `total > pageSize`, so
// an offset a refresh or a narrower filter has left out of range hides its own
// way back: the server answers the stale offset with an empty page while the
// control that could return to the first page is gone with it. Clamp an offset
// to the last page of the list it now points into.
function clampToLastPage(offset: number, total: number, pageSize: number): number {
  const lastPage = Math.max(0, Math.floor(Math.max(0, total - 1) / pageSize) * pageSize);
  return Math.min(offset, lastPage);
}

const StatCard: React.FC<{
  labelKey: MessageKey;
  value: React.ReactNode;
  hintKey: MessageKey;
  onClick?: () => void;
  active?: boolean;
}> = ({ labelKey, value, hintKey, onClick, active }) => {
  const { t } = useI18n();
  const interactive = typeof onClick === 'function';
  return (
    <div
      onClick={onClick}
      role={interactive ? 'button' : undefined}
      tabIndex={interactive ? 0 : undefined}
      onKeyDown={interactive ? (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          onClick!();
        }
      } : undefined}
      className={`rounded-xl border bg-white p-4 shadow-sm ${
        interactive ? 'cursor-pointer transition hover:border-blue-300 hover:shadow-md' : ''
      } ${active ? 'border-blue-400 ring-1 ring-blue-200' : 'border-gray-200'}`}
    >
      <p className="text-sm text-gray-500">{t(labelKey)}</p>
      <p className="mt-2 text-2xl font-semibold text-gray-900">{value}</p>
      <p className="mt-1 text-xs text-gray-400">{t(hintKey)}</p>
    </div>
  );
};

const Pagination: React.FC<{
  offset: number;
  pageSize: number;
  total: number;
  loading: boolean;
  onChange: (offset: number) => void;
  loadedCount?: number;
}> = ({ offset, pageSize, total, loading, onChange, loadedCount }) => {
  const visibleCount = loadedCount ?? Math.min(pageSize, Math.max(0, total - offset));
  const rangeEnd = visibleCount > 0 ? Math.min(offset + visibleCount, total) : offset;
  // `onChange` triggers a fresh single-page fetch (`limit = pageSize`), so
  // Prev steps to the adjacent `pageSize` slice before `offset` while Next
  // steps to the first unseen row right after the currently loaded rows.
  const prevOffset = Math.max(0, offset - pageSize);
  const nextOffset = offset + (visibleCount > 0 ? visibleCount : pageSize);
  const startPage = Math.floor(offset / pageSize) + 1;
  const endPage = rangeEnd > offset
    ? Math.floor((rangeEnd - 1) / pageSize) + 1
    : startPage;
  const pageCount = Math.max(1, Math.ceil(total / pageSize));
  const pageLabel = startPage === endPage
    ? `${startPage}/${pageCount}`
    : `${startPage}–${endPage}/${pageCount}`;
  const { t } = useI18n();
  return (
    <div className="flex items-center justify-between border-t border-gray-200 px-5 py-3 text-xs text-gray-500">
      <span>{visibleCount > 0 ? `${offset + 1}–${rangeEnd} / ${total}` : `0 / ${total}`}</span>
      <div className="flex items-center gap-2">
        <button
          type="button"
          disabled={offset === 0 || loading}
          onClick={() => onChange(prevOffset)}
          className="rounded border px-2 py-1 disabled:text-gray-300"
        >
          {t('common.prev')}
        </button>
        <span>{pageLabel}</span>
        <button
          type="button"
          disabled={visibleCount === 0 || nextOffset >= total || loading}
          onClick={() => onChange(nextOffset)}
          className="rounded border px-2 py-1 disabled:text-gray-300"
        >
          {t('common.next')}
        </button>
      </div>
    </div>
  );
};

export const SystemAuditPage: React.FC = () => {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { t, locale } = useI18n();
  const localeTag = useLocaleTag();
  const [activeTab, setActiveTab] = useState<AuditTab>('overview');
  const [summary, setSummary] = useState<SecuritySummary | null>(null);
  const [cases, setCases] = useState<SecurityRiskCase[]>([]);
  const [caseTotal, setCaseTotal] = useState(0);
  const [caseOffset, setCaseOffset] = useState(0);
  const [sessions, setSessions] = useState<SecuritySessionSummary[]>([]);
  const [sessionTotal, setSessionTotal] = useState(0);
  const [sessionOffset, setSessionOffset] = useState(0);
  const [events, setEvents] = useState<SecurityEventRecord[]>([]);
  const [eventTotal, setEventTotal] = useState(0);
  const [eventOffset, setEventOffset] = useState(0);
  const [selectedCase, setSelectedCase] = useState<SecurityRiskCaseDetail | null>(null);
  const [bindings, setBindings] = useState<EnforcementBinding[]>([]);
  const [loading, setLoading] = useState(false);
  const [detailLoading, setDetailLoading] = useState(false);
  const [error, setError] = useState('');
  const [reviewing, setReviewing] = useState(false);
  const [containmentDialogOpen, setContainmentDialogOpen] = useState(false);
  const [caseStatusFilter, setCaseStatusFilter] = useState<'all' | SecurityReviewStatus>('all');
  const [caseBlockedOnly, setCaseBlockedOnly] = useState(false);
  const [caseSort, setCaseSort] = useState<'time' | 'risk'>('time');
  const agentIdParam = searchParams.get('agent_id');
  const caseIdParam = searchParams.get('case_id');
  const [caseAgentFilter, setCaseAgentFilter] = useState<string | null>(() => agentIdParam);
  const [eventNextOffset, setEventNextOffset] = useState<number | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const caseRequestVersion = useRef(0);
  const reviewRequestVersion = useRef(0);
  const loadRequestVersion = useRef(0);
  const loadMoreRequestVersion = useRef(0);
  const loadInFlightRef = useRef(false);
  const loadMoreInFlightRef = useRef(false);
  const mountedRef = useRef(true);
  const lastAgentIdParamRef = useRef<string | null>(agentIdParam);
  const lastCaseIdParamRef = useRef<string | null>(null);
  const tRef = useRef(t);
  tRef.current = t;
  const queryRef = useRef({
    caseOffset,
    sessionOffset,
    eventOffset,
    caseAgentFilter,
    caseStatusFilter,
    caseBlockedOnly,
  });
  queryRef.current = {
    caseOffset,
    sessionOffset,
    eventOffset,
    caseAgentFilter,
    caseStatusFilter,
    caseBlockedOnly,
  };

  const load = useCallback(async (): Promise<'ok' | 'error' | 'stale'> => {
    loadRequestVersion.current += 1;
    const version = loadRequestVersion.current;
    loadMoreRequestVersion.current += 1;
    loadInFlightRef.current = true;
    loadMoreInFlightRef.current = false;
    setLoadingMore(false);
    setLoading(true);
    const query = queryRef.current;
    const results = await Promise.allSettled([
      fetchAuditSummary({ limit: 10 }),
      fetchSecurityCases({
        limit: CASE_PAGE_SIZE,
        offset: query.caseOffset,
        agent_id: query.caseAgentFilter ?? undefined,
        status: query.caseStatusFilter !== 'all' ? query.caseStatusFilter : undefined,
        blocked: query.caseBlockedOnly || undefined,
      }),
      fetchAuditSessions({ limit: SESSION_PAGE_SIZE, offset: query.sessionOffset }),
      fetchAuditEvents({ limit: EVENT_PAGE_SIZE, offset: query.eventOffset, include_details: true }),
      fetchEnforcementBindings(),
    ]);
    if (!mountedRef.current || loadRequestVersion.current !== version) return 'stale';
    const failures = results.filter((result) => result.status === 'rejected');
    if (results[0].status === 'fulfilled') setSummary(results[0].value.data);
    if (results[1].status === 'fulfilled') {
      setCases(results[1].value.data.items);
      setCaseTotal(results[1].value.data.total);
    } else {
      // These rows belong to the previous query, not the selected page/filter.
      setCases([]);
    }
    if (results[2].status === 'fulfilled') {
      setSessions(results[2].value.data.items.slice(0, SESSION_PAGE_SIZE));
      setSessionTotal(results[2].value.data.total);
    } else {
      setSessions([]);
    }
    if (results[3].status === 'fulfilled') {
      setEvents(results[3].value.data.items.slice(0, EVENT_PAGE_SIZE));
      setEventTotal(results[3].value.data.total);
      setEventNextOffset(results[3].value.data.next_offset ?? null);
    } else {
      setEvents([]);
      setEventNextOffset(null);
    }
    if (results[4].status === 'fulfilled') {
      setBindings(results[4].value.bindings);
    }
    setError(failures.length ? errorText((failures[0] as PromiseRejectedResult).reason, tRef.current) : '');
    loadInFlightRef.current = false;
    setLoading(false);
    return failures.length ? 'error' : 'ok';
  }, []);

  useEffect(() => {
    void load();
  }, [load, caseOffset, eventOffset, sessionOffset, caseAgentFilter, caseStatusFilter, caseBlockedOnly]);

  const openCase = useCallback(async (
    caseId: string,
    options?: { preserveError?: boolean },
  ) => {
    caseRequestVersion.current += 1;
    reviewRequestVersion.current += 1;
    const version = caseRequestVersion.current;
    setContainmentDialogOpen(false);
    setSelectedCase(null);
    setDetailLoading(true);
    if (!options?.preserveError) setError('');
    setReviewing(false);
    try {
      const response = await fetchSecurityCase(caseId);
      if (!mountedRef.current || caseRequestVersion.current !== version) return;
      setSelectedCase(response.data);
    } catch (nextError) {
      if (mountedRef.current && caseRequestVersion.current === version) {
        setError(errorText(nextError, tRef.current));
      }
    } finally {
      if (mountedRef.current && caseRequestVersion.current === version) {
        setDetailLoading(false);
      }
    }
  }, []);

  const refresh = async () => {
    const selectedCaseId = selectedCase?.case_id;
    const version = caseRequestVersion.current;
    const loadStatus = await load();
    if (!mountedRef.current) return;
    if (selectedCaseId && caseRequestVersion.current === version) {
      await openCase(selectedCaseId, { preserveError: loadStatus === 'error' });
    }
  };

  const handleContained = async (caseId: string) => {
    const version = caseRequestVersion.current;
    setContainmentDialogOpen(false);
    const loadStatus = await load();
    if (!mountedRef.current) return;
    if (caseRequestVersion.current === version) {
      await openCase(caseId, { preserveError: loadStatus === 'error' });
    }
  };

  const review = async (
    status: 'confirmed' | 'false_positive' | 'accepted_risk' | 'resolved',
  ) => {
    if (!selectedCase) return;
    if (!window.confirm(reviewConfirmText[status])) return;
    reviewRequestVersion.current += 1;
    const reviewVersion = reviewRequestVersion.current;
    const caseVersion = caseRequestVersion.current;
    const caseId = selectedCase.case_id;
    const stillSelected = () => (
      mountedRef.current
      && reviewRequestVersion.current === reviewVersion
      && caseRequestVersion.current === caseVersion
    );
    setReviewing(true);
    try {
      await reviewSecurityCase(caseId, status);
      if (!mountedRef.current) return;
      // The review already committed on the server: always refresh the list
      // (which also bumps loadRequestVersion to retire any pre-commit read),
      // and only re-open this case if it is still selected.
      const loadStatus = await load();
      if (stillSelected()) {
        await openCase(caseId, { preserveError: loadStatus === 'error' });
      }
    } catch (nextError) {
      if (stillSelected()) setError(errorText(nextError, tRef.current));
    } finally {
      if (stillSelected()) setReviewing(false);
    }
  };

  const totalCases = summary?.risk_cases_total ?? caseTotal;
  const openCases = summary?.risk_cases_open ?? 0;
  const blockedCases = summary?.risk_cases_blocked ?? 0;
  // The risk sort runs on the loaded page only, while paging follows the
  // server's updated_at order; sorting by risk would therefore hide the
  // highest-risk case on an unseen page. Lock the control to the honest
  // server order whenever the result spans more than one page.
  const caseSortLocked = caseTotal > CASE_PAGE_SIZE;
  const sortedEvidence = useMemo(() => (
    selectedCase ? [...selectedCase.evidence].sort((left, right) => (
      left.occurred_at_ns - right.occurred_at_ns
    )) : []
  ), [selectedCase]);
  const processTree = useMemo(() => buildProcessTree(sortedEvidence), [sortedEvidence]);
  // 当前案件对应 agent 的活跃保护状态：匹配 enforced/pending/degraded binding。
  // mode 含 enforce → 拦截保护；含 audit/observe → 审计保护；无活跃 binding → 未保护。
  const caseProtection = useMemo<'enforce' | 'audit' | 'none'>(() => {
    if (!selectedCase) return 'none';
    const active = bindings.filter((binding) => (
      binding.request.agent_id === selectedCase.agent_id
      && (binding.state === 'enforced' || binding.state === 'pending' || binding.state === 'degraded')
    ));
    if (active.length === 0) return 'none';
    // A binding stored before `policy_mode` existed carries its mode in the
    // DSL; reading the field alone reported an enforcing binding as audit-only.
    if (active.some((binding) => effectiveBindingMode(binding.request) === 'enforce')) return 'enforce';
    return 'audit';
  }, [bindings, selectedCase]);
  const displayedCases = useMemo(() => {
    let list = cases;
    if (caseAgentFilter) list = list.filter((item) => item.agent_id === caseAgentFilter);
    if (caseStatusFilter !== 'all') list = list.filter((item) => item.status === caseStatusFilter);
    if (caseBlockedOnly) list = list.filter((item) => item.blocked);
    const sorted = [...list];
    if (caseSort === 'risk' && !caseSortLocked) {
      sorted.sort((left, right) => right.risk_score - left.risk_score);
    } else {
      sorted.sort((left, right) => right.updated_at_ns - left.updated_at_ns);
    }
    return sorted;
  }, [cases, caseAgentFilter, caseStatusFilter, caseBlockedOnly, caseSort, caseSortLocked]);
  const flatProcessTree = useMemo(() => {
    const out: Array<{ node: ProcessTreeNode; depth: number }> = [];
    flattenProcessTree(processTree.roots, 0, out);
    return out;
  }, [processTree]);

  // Sync URL agent_id filter changes while mounted and reset to the first page.
  useEffect(() => {
    if (lastAgentIdParamRef.current === agentIdParam) return;
    lastAgentIdParamRef.current = agentIdParam;
    setCaseAgentFilter(agentIdParam);
    setCaseOffset(0);
  }, [agentIdParam]);

  // URL 参数: case_id 直接打开详情(不依赖当前页列表)
  useEffect(() => {
    if (!caseIdParam) {
      lastCaseIdParamRef.current = null;
      return;
    }
    if (lastCaseIdParamRef.current === caseIdParam) return;
    lastCaseIdParamRef.current = caseIdParam;
    setActiveTab('cases');
    void openCase(caseIdParam);
  }, [caseIdParam, openCase]);

  // Invalidate all in-flight async work on unmount while staying StrictMode-safe.
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      loadRequestVersion.current += 1;
      caseRequestVersion.current += 1;
      reviewRequestVersion.current += 1;
      loadMoreRequestVersion.current += 1;
      loadInFlightRef.current = false;
      loadMoreInFlightRef.current = false;
    };
  }, []);

  // Keep the disabled control showing the order that is actually applied.
  useEffect(() => {
    if (caseSortLocked && caseSort === 'risk') setCaseSort('time');
  }, [caseSortLocked, caseSort]);

  // A list can shrink under the current offset (a refresh prunes the expired
  // cases and their bindings, a filter narrows the rows), and each table above
  // renders its pager only while its total exceeds one page. Pull the offset
  // back into the list that is left instead of stranding the table on a page
  // the user cannot leave.
  useEffect(() => {
    setCaseOffset((current) => clampToLastPage(current, caseTotal, CASE_PAGE_SIZE));
  }, [caseTotal]);

  useEffect(() => {
    setSessionOffset((current) => clampToLastPage(current, sessionTotal, SESSION_PAGE_SIZE));
  }, [sessionTotal]);

  useEffect(() => {
    setEventOffset((current) => clampToLastPage(current, eventTotal, EVENT_PAGE_SIZE));
  }, [eventTotal]);

  const loadMoreEvents = async () => {
    if (
      eventNextOffset === null
      || loading
      || loadingMore
      || loadInFlightRef.current
      || loadMoreInFlightRef.current
    ) return;
    const version = loadRequestVersion.current;
    loadMoreRequestVersion.current += 1;
    const loadMoreVersion = loadMoreRequestVersion.current;
    loadMoreInFlightRef.current = true;
    setLoadingMore(true);
    try {
      const result = await fetchAuditEvents({ limit: EVENT_PAGE_SIZE, offset: eventNextOffset, include_details: true });
      // The list may have been reloaded while this page was in flight (another
      // page selected, a filter changed). Appending then would splice an old
      // page into the new list and duplicate rows.
      if (!mountedRef.current || loadMoreRequestVersion.current !== loadMoreVersion) return;
      if (loadRequestVersion.current !== version) return;
      setEvents((prev) => [...prev, ...result.data.items]);
      setEventTotal(result.data.total);
      setEventNextOffset(result.data.next_offset ?? null);
    } catch (e) {
      if (
        mountedRef.current
        && loadMoreRequestVersion.current === loadMoreVersion
        && loadRequestVersion.current === version
      ) {
        setError(errorText(e, tRef.current));
      }
    } finally {
      if (mountedRef.current && loadMoreRequestVersion.current === loadMoreVersion) {
        loadMoreInFlightRef.current = false;
        setLoadingMore(false);
      }
    }
  };

  // The case list is filtered server-side, so a filter change has to re-issue
  // the query (the loader's dependency list above carries the filters) and it
  // has to start from the first page: keeping the old offset would ask the
  // narrowed list for a page it no longer has, which the pager hides and the
  // user cannot leave.
  const changeCaseStatusFilter = (status: 'all' | SecurityReviewStatus) => {
    setCaseStatusFilter(status);
    setCaseOffset(0);
  };

  const changeCaseBlockedOnly = (blocked: boolean) => {
    setCaseBlockedOnly(blocked);
    setCaseOffset(0);
  };

  const clearCaseFilters = () => {
    setCaseStatusFilter('all');
    setCaseBlockedOnly(false);
    setCaseOffset(0);
  };

  const clearAgentFilter = () => {
    lastAgentIdParamRef.current = null;
    setCaseAgentFilter(null);
    setCaseOffset(0);
    const next = new URLSearchParams(searchParams);
    next.delete('agent_id');
    setSearchParams(next);
  };

  return (
    <div className="mx-auto w-full max-w-screen-2xl space-y-5 p-6">
      <header className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
        <div>
          <div className="flex items-center gap-3">
            <h1 className="text-2xl font-bold text-gray-900">{t('audit.title')}</h1>
            <span className="rounded-full bg-blue-100 px-2.5 py-1 text-xs font-semibold text-blue-700">
              {t('audit.badge.localData')}
            </span>
          </div>
          <p className="mt-1 text-sm text-gray-500">
            {t('audit.description')}
          </p>
        </div>
        <div className="flex gap-2">
          <button
            type="button"
            onClick={() => navigate('/security')}
            className="rounded-lg border border-gray-300 bg-white px-4 py-2 text-sm text-gray-700"
          >
            {t('audit.button.viewRawEvents')}
          </button>
          <button
            type="button"
            onClick={() => void refresh()}
            disabled={loading}
            className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white disabled:bg-blue-300"
          >
            {loading ? t('common.loading') : t('common.refresh')}
          </button>
        </div>
      </header>

      {error && (
        <div className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
          {error}
        </div>
      )}

      <section className="grid grid-cols-2 gap-4 lg:grid-cols-5">
        <StatCard labelKey="audit.stats.totalEvents.label" value={summary?.total ?? 0} hintKey="audit.stats.totalEvents.hint" />
        <StatCard labelKey="audit.stats.sessions.label" value={summary?.affected_sessions ?? sessionTotal} hintKey="audit.stats.sessions.hint" />
        <StatCard labelKey="audit.stats.cases.label" value={totalCases} hintKey="audit.stats.cases.hint" />
        <StatCard
          labelKey="audit.stats.open.label"
          value={openCases}
          hintKey="audit.stats.open.hint"
          onClick={() => { setActiveTab('cases'); changeCaseBlockedOnly(false); changeCaseStatusFilter('open'); }}
          active={activeTab === 'cases' && caseStatusFilter === 'open' && !caseBlockedOnly}
        />
        <StatCard
          labelKey="audit.stats.blocked.label"
          value={blockedCases}
          hintKey="audit.stats.blocked.hint"
          onClick={() => { setActiveTab('cases'); changeCaseStatusFilter('all'); changeCaseBlockedOnly(true); }}
          active={activeTab === 'cases' && caseBlockedOnly}
        />
      </section>

      <div className="flex gap-1 rounded-xl border border-gray-200 bg-white p-1 shadow-sm">
        {tabs.map((tab) => (
          <button
            key={tab.key}
            type="button"
            onClick={() => setActiveTab(tab.key)}
            className={`rounded-lg px-4 py-2 text-sm font-medium ${
              activeTab === tab.key ? 'bg-blue-600 text-white' : 'text-gray-600 hover:bg-gray-50'
            }`}
          >
            {tab.labelKey ? t(tab.labelKey) : tab.key}
          </button>
        ))}
      </div>

      {(activeTab === 'overview' || activeTab === 'cases') && (
        <section className="grid min-h-[520px] grid-cols-1 gap-5 xl:grid-cols-[minmax(360px,0.85fr)_minmax(0,1.65fr)]">
          <div className="overflow-hidden rounded-xl border border-gray-200 bg-white shadow-sm">
            <div className="border-b border-gray-200 px-5 py-4">
              <h2 className="font-semibold text-gray-900">{t('audit.tab.cases')}</h2>
              <p className="mt-1 text-xs text-gray-500">{t('audit.cases.description')}</p>
              <div className="mt-3 flex flex-wrap items-center gap-2 text-xs">
                <select
                  value={caseStatusFilter}
                  onChange={(event) => changeCaseStatusFilter(event.target.value as 'all' | SecurityReviewStatus)}
                  className="rounded border border-gray-300 bg-white px-2 py-1 text-gray-700"
                >
                  <option value="all">全部状态</option>
                  <option value="open">待研判</option>
                  <option value="confirmed">已确认</option>
                  <option value="false_positive">误报</option>
                  <option value="accepted_risk">已接受</option>
                  <option value="resolved">已处置</option>
                </select>
                <select
                  value={caseSort}
                  onChange={(event) => setCaseSort(event.target.value as 'time' | 'risk')}
                  disabled={caseSortLocked}
                  title={caseSortLocked ? `案件超过 ${CASE_PAGE_SIZE} 条时，排序只覆盖当前页，已禁用"按风险分"` : undefined}
                  className="rounded border border-gray-300 bg-white px-2 py-1 text-gray-700 disabled:cursor-not-allowed disabled:bg-gray-100 disabled:text-gray-400"
                >
                  <option value="time">按时间</option>
                  <option value="risk">按风险分</option>
                </select>
                <label className="flex items-center gap-1 text-gray-600">
                  <input type="checkbox" checked={caseBlockedOnly} onChange={(event) => changeCaseBlockedOnly(event.target.checked)} />
                  仅已拦截
                </label>
                {(caseStatusFilter !== 'all' || caseBlockedOnly) && (
                  <button
                    type="button"
                    onClick={clearCaseFilters}
                    className="text-blue-600"
                  >
                    清除筛选
                  </button>
                )}
                {caseAgentFilter && (
                  <span className="inline-flex items-center gap-1 rounded-full bg-blue-100 px-2 py-0.5 text-xs text-blue-700">
                    已按 Agent: {caseAgentFilter} 过滤
                    <button type="button" onClick={clearAgentFilter} className="ml-0.5 text-blue-500 hover:text-blue-800">✕</button>
                  </span>
                )}
              </div>
            </div>
            <div className="divide-y divide-gray-100">
              {displayedCases.length === 0 ? (
                <p className="px-5 py-12 text-center text-sm text-gray-400">
                  {cases.length === 0 ? t('audit.cases.empty') : '当前筛选条件下暂无案件'}
                </p>
              ) : displayedCases.map((item) => (
                <button
                  key={item.case_id}
                  type="button"
                  onClick={() => void openCase(item.case_id)}
                  className={`block w-full px-5 py-4 text-left hover:bg-gray-50 ${
                    selectedCase?.case_id === item.case_id ? 'bg-blue-50' : ''
                  }`}
                >
                  <div className="flex items-start justify-between gap-3">
                    <div>
                      <p className="font-medium text-gray-900">{translateRuleReason(item.summary, locale)}</p>
                      <p className="mt-1 text-xs text-gray-500">
                        {item.agent_id} · {item.session_id || t('audit.case.noSession')} · {formatTime(item.updated_at_ns, localeTag)}
                      </p>
                    </div>
                    <span className={`rounded-full px-2 py-1 text-xs font-semibold ${severityStyle[item.severity]}`}>
                      {item.risk_score}
                    </span>
                  </div>
                  <div className="mt-3 flex items-center gap-2 text-xs">
                    <span className="rounded bg-gray-100 px-2 py-1 text-gray-600">{statusLabel[item.status] ? t(statusLabel[item.status]) : item.status}</span>
                    <span className={item.blocked ? 'text-red-600' : 'text-amber-600'}>
                      {item.blocked ? t('audit.case.blocked') : t('audit.case.notBlocked')}
                    </span>
                  </div>
                </button>
              ))}
            </div>
            {caseTotal > CASE_PAGE_SIZE && (
              <PaginationNew
                total={caseTotal}
                limit={CASE_PAGE_SIZE}
                offset={caseOffset}
                onPageChange={setCaseOffset}
              />
            )}
          </div>

          <div className="rounded-xl border border-gray-200 bg-white shadow-sm">
            {!selectedCase ? (
              <div className="flex h-full min-h-[420px] items-center justify-center text-sm text-gray-400">
                {detailLoading ? t('audit.evidence.loading') : t('audit.evidence.selectCasePlaceholder')}
              </div>
            ) : (
              <div>
                <div className="border-b border-gray-200 p-5">
                  <div className="flex flex-wrap items-start justify-between gap-4">
                    <div>
                      <p className="text-xs font-medium text-gray-500">{t('audit.case.summaryTitle')}</p>
                      <div className="mt-1 flex flex-wrap items-center gap-2">
                        <h2 className="text-xl font-semibold text-gray-900">{translateRuleReason(selectedCase.summary, locale)}</h2>
                        {caseProtection === 'enforce' ? (
                          <span className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-green-100 text-green-700">拦截保护中</span>
                        ) : caseProtection === 'audit' ? (
                          <span className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-blue-100 text-blue-700">审计保护中</span>
                        ) : (
                          <span className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium bg-gray-100 text-gray-600">未保护</span>
                        )}
                      </div>
                      <p className="mt-2 text-sm text-gray-600">
                        {t('audit.case.summaryLine', { decision: decisionText(selectedCase, t), riskScore: selectedCase.risk_score, policyRevision: selectedCase.policy_revision })}
                      </p>
                    </div>
                    <button
                      type="button"
                      disabled={reviewing || selectedCase.status === 'confirmed'}
                      onClick={() => void review('confirmed')}
                      className="rounded-lg bg-red-600 px-4 py-2 text-sm font-medium text-white disabled:bg-gray-300"
                    >
                      {t('audit.button.confirmRisk')}
                    </button>
                  </div>
                  <div className="mt-4 flex flex-wrap gap-2 text-xs">
                    <button type="button" disabled={reviewing} onClick={() => void review('false_positive')} className="rounded border px-3 py-1.5 text-gray-600 disabled:opacity-40">{t('audit.button.markFalsePositive')}</button>
                    <button type="button" disabled={reviewing} onClick={() => void review('accepted_risk')} className="rounded border px-3 py-1.5 text-gray-600 disabled:opacity-40">{t('audit.button.acceptRisk')}</button>
                    {!selectedCase.containment && (
                      <button type="button" disabled={reviewing} onClick={() => void review('resolved')} className="rounded border px-3 py-1.5 text-gray-600 disabled:opacity-40">{t('audit.button.markResolved')}</button>
                    )}
                    <button type="button" onClick={() => navigate(`/enforcement?highlight_binding=${selectedCase.containment?.binding_id || ''}&policy_id=${selectedCase.policy_id || ''}`)} className="rounded border border-blue-200 px-3 py-1.5 text-blue-700">查看拦截策略</button>
                  </div>
                  {(containmentEligible(selectedCase) || selectedCase.containment) && (
                    <ContainmentLifecycleCard
                      action={selectedCase.containment}
                      loading={false}
                      error={false}
                      canUpgrade={containmentEligible(selectedCase)}
                      reviewing={reviewing}
                      onUpgrade={() => setContainmentDialogOpen(true)}
                      onResolve={() => void review('resolved')}
                    />
                  )}
                </div>
                {flatProcessTree.length > 0 && (
                  <div className="border-b border-gray-200 p-5">
                    <div className="flex items-center justify-between gap-3">
                      <h3 className="font-semibold text-gray-900">进程树</h3>
                      <span className="rounded-full bg-gray-100 px-2.5 py-1 text-xs font-medium text-gray-500">
                        {processTree.count} 个进程
                      </span>
                    </div>
                    <p className="mt-1 text-xs text-gray-500">
                      根据 PID、PPID 与标签继承事件还原本次风险链路。
                    </p>
                    <div className="mt-4 space-y-3">
                      {flatProcessTree.map(({ node, depth }) => (
                        <div
                          key={node.pid}
                          className="flex items-start gap-2"
                          style={{ marginLeft: depth * 28 }}
                        >
                          {depth > 0 && (
                            <span className="mt-3 select-none font-mono text-base text-gray-300" aria-hidden="true">
                              ↳
                            </span>
                          )}
                          <div
                            className={`flex-1 rounded-lg border px-4 py-3 ${
                              depth === 0 ? 'border-gray-200 bg-white' : 'border-gray-200 bg-gray-50'
                            }`}
                          >
                            <p className="font-semibold text-gray-900">
                              {depth === 0 ? `PID ${node.pid}` : `子进程 · PID ${node.pid}`}
                            </p>
                            <p className="mt-0.5 text-xs text-gray-500">
                              {depth === 0 ? '进程树入口' : `父进程 PID ${node.ppid ?? '—'}`}
                            </p>
                            {node.labels.length > 0 && (
                              <div className="mt-2 flex flex-wrap gap-1.5">
                                {node.labels.map((label) => (
                                  <span
                                    key={label}
                                    className="rounded bg-amber-100 px-2 py-0.5 text-xs font-semibold text-amber-800"
                                  >
                                    {label}
                                  </span>
                                ))}
                              </div>
                            )}
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>
                )}
                <div className="p-5">
                  <h3 className="font-semibold text-gray-900">{t('audit.evidence.fullChainTitle')}</h3>
                  <div className="mt-4 space-y-1">
                    {sortedEvidence.map((item, index) => (
                      <div key={item.event_id} className="relative flex gap-4 pb-5">
                        {index < sortedEvidence.length - 1 && <span className="absolute left-[11px] top-6 h-full w-px bg-gray-200" />}
                        <span className={`relative mt-1 h-6 w-6 shrink-0 rounded-full border-4 border-white ${
                          item.event_type === 'policy_decision' ? 'bg-red-500' : 'bg-blue-500'
                        }`} />
                        <div className="min-w-0 flex-1 rounded-lg border border-gray-200 px-4 py-3">
                          <div className="flex items-center justify-between gap-3">
                            <p className="font-medium text-gray-900">{eventLabel[item.event_type] ? t(eventLabel[item.event_type]) : item.event_type}</p>
                            <span className="text-xs text-gray-400">PID {item.identity.pid}</span>
                          </div>
                          <p className="mt-1 break-all text-sm text-gray-600">{evidenceSummary(item, t)}</p>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              </div>
            )}
          </div>
        </section>
      )}

      {activeTab === 'sessions' && (
        <section className="overflow-hidden rounded-xl border border-gray-200 bg-white shadow-sm">
          <div className="border-b px-5 py-4">
            <h2 className="font-semibold">{t('audit.tab.sessions')}</h2>
          </div>
          <table className="w-full text-left text-sm">
            <thead className="bg-gray-50 text-xs text-gray-500">
              <tr>
                <th className="px-5 py-3">{t('common.session')}</th>
                <th>{t('audit.sessions.systemEvents')}</th>
                <th>{t('audit.sessions.timeRange')}</th>
                <th>{t('audit.sessions.entryPoint')}</th>
              </tr>
            </thead>
            <tbody className="divide-y">
              {sessions.map((session) => (
                <tr key={session.session_id}>
                  <td className="px-5 py-4 font-mono text-xs">{session.session_id}</td>
                  <td>{session.security_event_count ?? 0}</td>
                  <td>{formatTime(session.first_seen_ns ?? 0, localeTag)} ～ {formatTime(session.last_seen_ns ?? 0, localeTag)}</td>
                  <td><button type="button" onClick={() => navigate('/security')} className="text-blue-600">{t('audit.sessions.viewTimeline')}</button></td>
                </tr>
              ))}
            </tbody>
          </table>
          {sessionTotal > SESSION_PAGE_SIZE && (
            <Pagination
              offset={sessionOffset}
              pageSize={SESSION_PAGE_SIZE}
              total={sessionTotal}
              loadedCount={sessions.length}
              loading={loading}
              onChange={setSessionOffset}
            />
          )}
        </section>
      )}

      {activeTab === 'events' && (
        <section className="overflow-hidden rounded-xl border border-gray-200 bg-white shadow-sm">
          <div className="flex items-center justify-between border-b px-5 py-4">
            <h2 className="font-semibold">{t('audit.tab.events')}</h2>
            <button type="button" onClick={() => navigate('/security')} className="text-sm text-blue-600">{t('nav.securityObservability')}</button>
          </div>
          <table className="w-full text-left text-sm">
            <thead className="bg-gray-50 text-xs text-gray-500">
              <tr>
                <th className="px-5 py-3">{t('sec.eventType')}</th>
                <th>{t('common.session')}</th>
                <th>PID</th>
                <th>{t('audit.events.result')}</th>
              </tr>
            </thead>
            <tbody className="divide-y">
              {events.map((event) => (
                <tr key={event.event_id}>
                  <td className="px-5 py-4">{eventLabel[String(event.event_type)] ? t(eventLabel[String(event.event_type)]) : (event.event_type || t('audit.event.fallback'))}</td>
                  <td className="font-mono text-xs">{event.session_id || '—'}</td>
                  <td>{event.pid ?? '—'}</td>
                  <td>{event.result || '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {eventTotal > EVENT_PAGE_SIZE && (
            <Pagination
              offset={eventOffset}
              pageSize={EVENT_PAGE_SIZE}
              total={eventTotal}
              loadedCount={events.length}
              loading={loading || loadingMore}
              onChange={setEventOffset}
            />
          )}
          {eventNextOffset !== null && (
            <div className="border-t border-gray-200 px-5 py-3 text-center">
              <button
                type="button"
                disabled={loading || loadingMore}
                onClick={() => void loadMoreEvents()}
                className="rounded-lg border border-gray-300 px-4 py-2 text-sm text-gray-700 hover:bg-gray-50 disabled:opacity-50"
              >
                {loadingMore ? '加载中...' : '加载更多'}
              </button>
            </div>
          )}
        </section>
      )}

      {selectedCase && (
        <ContainmentDialog
          caseId={selectedCase.case_id}
          open={containmentDialogOpen}
          onClose={() => setContainmentDialogOpen(false)}
          onContained={() => void handleContained(selectedCase.case_id)}
        />
      )}
    </div>
  );
};
