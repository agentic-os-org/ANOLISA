/**
 * Trajectory reuse labels: review what the rules decided and settle it.
 *
 * The page exists because the automatic verdicts are not trustworthy on their
 * own. Measured on real data, the deterministic rules produced seven `bad`
 * labels and every one was wrong, so `bad` is now a verdict only a person or a
 * reviewed model may reach. Confirming is therefore not busywork: it is the
 * step that turns a guess into a person-settled label.
 *
 * Both verdicts stay on screen for the same reason they stay in the database —
 * seeing what the rules said next to what a person decided is how a misfiring
 * rule gets noticed.
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { sameMembers } from '../utils/setSelection';

import { useI18n } from '../i18n';
import {
  confirmReuseLabels,
  decideReuseLabel,
  fetchReuseLabelStats,
  fetchReuseSessions,
  runReuseJudgements,
  runReuseTriage,
} from '../utils/apiClient';
import {
  ASSIGNABLE_LABELS,
  type ConfirmState,
  type JudgeReport,
  type LabelStatsResponse,
  type SessionLabelView,
  type TrajectoryLabel,
  type TriageReport,
} from '../types/reuse';

const LABEL_STYLES: Record<TrajectoryLabel, string> = {
  good: 'bg-green-100 text-green-800 border-green-300',
  bad: 'bg-red-100 text-red-800 border-red-300',
  useless: 'bg-gray-100 text-gray-600 border-gray-300',
  unknown: 'bg-amber-50 text-amber-800 border-amber-300',
};

const STATE_STYLES: Record<ConfirmState, string> = {
  unconfirmed: 'text-gray-500',
  confirmed: 'text-green-700',
  overridden: 'text-blue-700',
};

/** Rows per request. The list is for working through, not for browsing. */
const PAGE_LIMIT = 200;

/**
 * A label for a trajectory that has no title.
 *
 * Real Qoder transcripts often record only the tool loop, with no user text to
 * lift a title from. A bare UUID is unrecognisable, so fall back to the project
 * and the day it ran — enough to place the session — and only to the id when
 * even those are missing.
 */
function fallbackName(row: SessionLabelView): string {
  const parts: string[] = [];
  if (row.project) parts.push(row.project);
  if (row.started_at) parts.push(row.started_at.slice(0, 10));
  return parts.length > 0 ? parts.join(' · ') : row.session_id;
}

const LabelBadge: React.FC<{ label: TrajectoryLabel; title?: string }> = ({ label, title }) => (
  <span
    title={title}
    className={`inline-block rounded border px-2 py-0.5 text-xs font-medium ${LABEL_STYLES[label]}`}
  >
    {label}
  </span>
);

export const ReuseLabelsPage: React.FC = () => {
  const { t } = useI18n();
  const [rows, setRows] = useState<SessionLabelView[]>([]);
  const [labelFilter, setLabelFilter] = useState<TrajectoryLabel | ''>('');
  const [stateFilter, setStateFilter] = useState<ConfirmState | ''>('');
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  /** Batch judging progress, `done/total`. Each row is one paid request that
   * takes seconds, so a batch of twenty can run for minutes — without this
   * counter the only feedback was a disabled button. */
  const [judgeProgress, setJudgeProgress] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [triage, setTriage] = useState<TriageReport | null>(null);
  const [judge, setJudge] = useState<JudgeReport | null>(null);
  const [stats, setStats] = useState<LabelStatsResponse | null>(null);
  /** Which result panel is shown. The buttons look like tabs, so they behave
   * like tabs: clicking selects, the active one is highlighted, and the result
   * area shows one panel at a time instead of stacking every result ever
   * produced. */
  const [panel, setPanel] = useState<'triage' | 'judge' | 'stats' | null>(null);
  const [listError, setListError] = useState<string | null>(null);
  /** Which quick-pick criterion the dropdown currently shows. Tracked so the
   * control reflects reality after a pick — including when free checkbox
   * edits make the selection no longer match any criterion, in which case it
   * falls back to the placeholder. */
  const [selectMode, setSelectMode] = useState<string>('');
  // Filter changes re-issue `load`; only the newest request may touch the
  // state, or a slow older response lands last and the table shows rows that
  // violate the active label/confirm-state filter — and its selection reset
  // discards rows the user already ticked under the new filter.
  const loadRequestIdRef = useRef(0);
  // The filters as of the newest render. Judging and triage run for minutes
  // and refetch when they finish; that refetch must honour whatever filter the
  // reader picked in the meantime, not the one captured when the action
  // started — otherwise it becomes the newest request and repopulates the
  // table with rows that violate the active filter.
  const labelFilterRef = useRef(labelFilter);
  labelFilterRef.current = labelFilter;
  const stateFilterRef = useRef(stateFilter);
  stateFilterRef.current = stateFilter;
  // Tracks an uncompleted list read so row actions that land after it started
  // replace that pre-commit snapshot instead of letting it clobber the settled row.
  const pendingLoadIdRef = useRef<number | null>(null);
  const mountedRef = useRef(true);
  // Synchronous re-entrancy guard: React's `disabled={busy !== null}` only
  // takes effect after re-render, so rapid double-clicks could otherwise start
  // duplicate mutations or paid LLM judge loops.
  const busyRef = useRef(false);
  const activeActionControllerRef = useRef<AbortController | null>(null);
  const loadControllerRef = useRef<AbortController | null>(null);

  const load = useCallback(async () => {
    if (!mountedRef.current) return;
    const requestId = ++loadRequestIdRef.current;
    pendingLoadIdRef.current = requestId;
    loadControllerRef.current?.abort();
    const controller = new AbortController();
    loadControllerRef.current = controller;
    setLoading(true);
    setListError(null);
    setActionError(null);
    try {
      const response = await fetchReuseSessions(
        {
          label: labelFilterRef.current || undefined,
          confirmState: stateFilterRef.current || undefined,
          limit: PAGE_LIMIT,
        },
        { signal: controller.signal },
      );
      if (requestId !== loadRequestIdRef.current || controller.signal.aborted) return;
      setRows(response.sessions);
      // Selections that are no longer on screen would be confirmed invisibly.
      setSelected(new Set());
      setSelectMode('');
    } catch (e) {
      if (requestId === loadRequestIdRef.current && !controller.signal.aborted) {
        setListError(e instanceof Error ? e.message : String(e));
      }
    } finally {
      if (loadControllerRef.current === controller) {
        loadControllerRef.current = null;
      }
      if (requestId === loadRequestIdRef.current) {
        pendingLoadIdRef.current = null;
        if (mountedRef.current) {
          setLoading(false);
        }
      }
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      ++loadRequestIdRef.current;
      pendingLoadIdRef.current = null;
      loadControllerRef.current?.abort();
      loadControllerRef.current = null;
      activeActionControllerRef.current?.abort();
      activeActionControllerRef.current = null;
      busyRef.current = false;
    };
  }, []);

  useEffect(() => {
    void load();
  }, [load, labelFilter, stateFilter]);

  const clearFilteredRows = () => {
    // A response for the previous filter may settle before the next effect.
    ++loadRequestIdRef.current;
    pendingLoadIdRef.current = null;
    loadControllerRef.current?.abort();
    loadControllerRef.current = null;
    setRows([]);
    setSelected(new Set());
    setSelectMode('');
    setListError(null);
    setActionError(null);
    setLoading(true);
  };

  const counts = useMemo(() => {
    const tally: Record<string, number> = {};
    rows.forEach((row) => {
      tally[row.effective_label] = (tally[row.effective_label] ?? 0) + 1;
    });
    return tally;
  }, [rows]);

  const pendingCount = useMemo(
    () => rows.filter((row) => !row.human_backed).length,
    [rows],
  );

  /** Keep matching rows in place, and remove decisions outside the current
   * queue from both the list and its selection. */
  const replaceRow = (updated: SessionLabelView) => {
    const matches = (!labelFilterRef.current || updated.effective_label === labelFilterRef.current)
      && (!stateFilterRef.current || updated.confirm_state === stateFilterRef.current);
    setRows((current) =>
      current.flatMap((row) => row.session_id === updated.session_id
        ? (matches ? [updated] : []) : [row]),
    );
    if (!matches) {
      setSelected((current) => {
        const next = new Set(current);
        next.delete(updated.session_id);
        return next;
      });
      setSelectMode('');
    }
  };

  const runAction = async (
    key: string,
    action: (signal: AbortSignal) => Promise<void>,
  ) => {
    if (busyRef.current || !mountedRef.current) return;
    busyRef.current = true;
    const controller = new AbortController();
    activeActionControllerRef.current = controller;
    setBusy(key);
    setActionError(null);
    try {
      await action(controller.signal);
    } catch (e) {
      if (mountedRef.current && !controller.signal.aborted) {
        setActionError(e instanceof Error ? e.message : String(e));
      }
    } finally {
      if (activeActionControllerRef.current === controller) {
        activeActionControllerRef.current = null;
        busyRef.current = false;
        if (mountedRef.current) {
          setBusy(null);
        }
      }
    }
  };

  const onDecide = (row: SessionLabelView, label?: TrajectoryLabel) =>
    runAction(`decide:${row.session_id}`, async (signal) => {
      const updated = await decideReuseLabel(row.session_id, {
        action: label ? 'override' : 'confirm',
        label,
      });
      if (signal.aborted || !mountedRef.current) return;
      if (pendingLoadIdRef.current !== null) {
        await load();
        return;
      }
      replaceRow(updated);
    });

  const onConfirmSelected = () =>
    runAction('batch', async (signal) => {
      // The selection may now include rows a person already settled (the
      // checkboxes were freed so the model judge could aim at them); batch
      // confirm only applies to rows still awaiting a decision.
      const undecided = rows
        .filter((row) => selected.has(row.session_id) && !row.human_backed)
        .map((row) => row.session_id);
      if (undecided.length === 0) {
        return;
      }
      await confirmReuseLabels(undecided);
      if (signal.aborted || !mountedRef.current) return;
      await load();
    });

  const onTriage = () =>
    runAction('triage', async (signal) => {
      const report = await runReuseTriage(1000);
      if (signal.aborted || !mountedRef.current) return;
      setTriage(report);
      setPanel('triage');
      await load();
    });

  // The running request may already be billed. Stop only the queued rows.
  const stopJudgeRef = useRef(false);
  const [stoppingJudge, setStoppingJudge] = useState(false);

  const onJudge = () =>
    runAction('judge', async (signal) => {
      // An explicit selection means the reviewer chose exactly what to judge —
      // including rows the automatic candidate filter would skip (already
      // judged, or not `unknown`). No selection keeps the automatic pick:
      // unjudged `unknown` rows the rules could not place.
      const picked = Array.from(selected);
      // Judged one row per request rather than as one batch: each request is
      // seconds of paid LLM time, and per-row requests give the reader a live
      // counter instead of a single long request whose only feedback was a
      // disabled button.
      const ids =
        picked.length > 0
          ? picked
          : rows
              .filter(
                (row) =>
                  row.effective_label === 'unknown' &&
                  !row.llm_label &&
                  !row.human_backed,
              )
              .map((row) => row.session_id)
              .slice(0, 20);
      stopJudgeRef.current = false;
      setStoppingJudge(false);
      const report: JudgeReport = {
        examined: 0,
        judged: 0,
        skipped: 0,
        failed: 0,
        downgraded: 0,
        judged_good: 0,
        judged_bad: 0,
        judged_unclear: 0,
      };
      try {
        for (const [i, id] of ids.entries()) {
          if (signal.aborted || !mountedRef.current) return;
          if (stopJudgeRef.current) break;
          report.examined += 1;
          setJudgeProgress(`${i + 1}/${ids.length}`);
          try {
            const one = await runReuseJudgements({ sessionIds: [id] }, { signal });
            if (signal.aborted || !mountedRef.current) return;
            report.judged += one.judged;
            report.skipped += one.skipped;
            report.failed += one.failed;
            report.downgraded += one.downgraded;
            report.judged_good += one.judged_good;
            report.judged_bad += one.judged_bad;
            report.judged_unclear += one.judged_unclear;
          } catch {
            if (signal.aborted || !mountedRef.current) return;
            report.failed += 1;
          }
        }
        if (signal.aborted || !mountedRef.current) return;
        setJudgeProgress(null);
        setJudge(report);
        setPanel('judge');
        await load();
      } finally {
        if (mountedRef.current) {
          setJudgeProgress(null);
        }
      }
    });

  /** Re-judges one row by name. Each press is a paid request, which is the
   * reason this is a per-row button rather than something that happens on
   * its own. A human decision still wins: the verdict lands in the model
   * column, and the row keeps the settled label until a person changes it. */
  const onRejudge = (row: SessionLabelView) =>
    runAction(`rejudge:${row.session_id}`, async (signal) => {
      const report = await runReuseJudgements({ sessionIds: [row.session_id] }, { signal });
      if (signal.aborted || !mountedRef.current) return;
      setJudge(report);
      setPanel('judge');
      if (pendingLoadIdRef.current !== null) {
        await load();
        return;
      }
      // Refetch and swap the row in place, so the list does not reorder
      // under the reader's cursor — the row itself may well have moved in
      // sort order, since judging bumps `updated_at`.
      const requestedLabel = labelFilterRef.current;
      const requestedState = stateFilterRef.current;
      const loadIdBeforeRefresh = loadRequestIdRef.current;
      const refreshed = await fetchReuseSessions(
        {
          label: requestedLabel || undefined,
          confirmState: requestedState || undefined,
          limit: PAGE_LIMIT,
        },
        { signal },
      );
      if (signal.aborted || !mountedRef.current) return;
      if (pendingLoadIdRef.current !== null) {
        await load();
        return;
      }
      if (
        loadRequestIdRef.current !== loadIdBeforeRefresh ||
        labelFilterRef.current !== requestedLabel ||
        stateFilterRef.current !== requestedState
      ) {
        return;
      }
      const updated = refreshed.sessions.find(
        (fresh) => fresh.session_id === row.session_id,
      );
      if (updated) {
        replaceRow(updated);
      } else if (requestedLabel || requestedState) {
        setRows((current) => current.filter((item) => item.session_id !== row.session_id));
        setSelected((current) => {
          if (!current.has(row.session_id)) return current;
          const next = new Set(current);
          next.delete(row.session_id);
          return next;
        });
        setSelectMode('');
      }
    });

  const onStats = () =>
    runAction('stats', async (signal) => {
      const nextStats = await fetchReuseLabelStats();
      if (signal.aborted || !mountedRef.current) return;
      setStats(nextStats);
      setPanel('stats');
    });

  const toggle = (sessionId: string) => {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(sessionId)) next.delete(sessionId);
      else next.add(sessionId);
      return next;
    });
    // A hand edit means the selection is no longer a pure criterion match.
    setSelectMode('');
  };

  const toggleAllPending = () => {
    const pending = new Set(rows.filter((row) => !row.human_backed).map((row) => row.session_id));
    setSelected((current) => (sameMembers(current, pending) ? new Set() : pending));
    // The pending set is not one of the dropdown criteria, so the dropdown
    // must stop claiming the selection matches one.
    setSelectMode('');
  };

  /**
   * Selects a slice of the rows by criterion, replacing the selection. Used by
   * the "select" dropdown so a reviewer can aim the model judge (or batch
   * confirm) at a coherent group — everything, the rows the rules could not
   * place, or the rows a model has already seen — without ticking boxes one by
   * one. Re-selecting the same criterion clears it, so the control toggles.
   */
  const selectBy = (mode: 'all' | 'unknown' | 'judged' | 'none') => {
    setSelectMode(mode === 'none' ? '' : mode);
    if (mode === 'none') {
      setSelected(new Set());
      return;
    }
    const ids = new Set(
      rows
        .filter((row) => {
          if (mode === 'all') return true;
          if (mode === 'unknown') return row.effective_label === 'unknown' && !row.human_backed;
          return Boolean(row.llm_label);
        })
        .map((row) => row.session_id),
    );
    // Toggle off only when this criterion's rows are the current selection:
    // a hand-picked selection of the same size is a different selection.
    setSelected((current) => (sameMembers(current, ids) ? new Set() : ids));
  };

  const stopJudgeButton = (sizeClass: string) =>
    busy === 'judge' && judgeProgress && (
      <button
        type="button"
        disabled={stoppingJudge}
        onClick={() => {
          stopJudgeRef.current = true;
          setStoppingJudge(true);
        }}
        className={`rounded border border-amber-600 ${sizeClass} text-amber-800 disabled:opacity-50`}
      >
        {stoppingJudge ? t('reuse.stoppingJudge') : t('reuse.stopJudge')}
      </button>
    );

  return (
    <div className="p-6 space-y-4">
      <header className="space-y-1">
        <h1 className="text-2xl font-semibold text-gray-900">{t('reuse.title')}</h1>
        <p className="max-w-3xl text-sm text-gray-600">{t('reuse.intro')}</p>
      </header>

      <section className="flex flex-wrap items-center gap-3 rounded border border-gray-200 bg-white p-3">
        <button
          type="button"
          onClick={onTriage}
          disabled={busy !== null}
          className={`rounded px-3 py-1.5 text-sm disabled:opacity-50 ${
            panel === 'triage'
              ? 'bg-blue-700 text-white ring-2 ring-blue-300'
              : 'bg-blue-600 text-white'
          }`}
        >
          {busy === 'triage' ? t('reuse.running') : t('reuse.runTriage')}
        </button>
        <button
          type="button"
          onClick={onJudge}
          disabled={loading || rows.length === 0 || busy !== null}
          title={
            selected.size > 0 ? t('reuse.runJudgeSelectedHint') : t('reuse.runJudgeHint')
          }
          className={`rounded border px-3 py-1.5 text-sm disabled:opacity-50 ${
            panel === 'judge'
              ? 'border-blue-700 bg-blue-50 text-blue-900 ring-2 ring-blue-300'
              : 'border-blue-600 text-blue-700'
          }`}
        >
          {busy === 'judge'
            ? judgeProgress
              ? `${t('reuse.judging')} ${judgeProgress}`
              : t('reuse.running')
            : selected.size > 0
              ? t('reuse.runJudgeSelected', { count: selected.size })
              : t('reuse.runJudge')}
        </button>
        {stopJudgeButton('px-3 py-1.5 text-sm')}
        <button
          type="button"
          onClick={onStats}
          disabled={busy !== null}
          className={`rounded border px-3 py-1.5 text-sm disabled:opacity-50 ${
            panel === 'stats'
              ? 'border-gray-700 bg-gray-100 text-gray-900 ring-2 ring-gray-300'
              : 'border-gray-300 text-gray-700'
          }`}
        >
          {t('reuse.showStats')}
        </button>
        <span className="mx-2 h-5 w-px bg-gray-200" />

        <select
          value={labelFilter}
          onChange={(e) => {
            const value = e.target.value as TrajectoryLabel | '';
            if (value === labelFilter) return;
            clearFilteredRows();
            setLabelFilter(value);
          }}
          className="rounded border border-gray-300 px-2 py-1 text-sm"
        >
          <option value="">{t('reuse.filterAllLabels')}</option>
          {(['good', 'bad', 'useless', 'unknown'] as TrajectoryLabel[]).map((label) => (
            <option key={label} value={label}>
              {label}
            </option>
          ))}
        </select>
        <select
          value={stateFilter}
          onChange={(e) => {
            const value = e.target.value as ConfirmState | '';
            if (value === stateFilter) return;
            clearFilteredRows();
            setStateFilter(value);
          }}
          className="rounded border border-gray-300 px-2 py-1 text-sm"
        >
          <option value="">{t('reuse.filterAllStates')}</option>
          {(['unconfirmed', 'confirmed', 'overridden'] as ConfirmState[]).map((state) => (
            <option key={state} value={state}>
              {state}
            </option>
          ))}
        </select>

        <span className="ml-auto text-sm text-gray-600">
          {t('reuse.summary', {
            total: rows.length,
            pending: pendingCount,
          })}
        </span>
      </section>

      {(listError || actionError) && (
        <div className="rounded border-l-4 border-l-red-500 bg-red-50 p-3 text-sm text-red-800">
          {listError && <div>{listError}</div>}
          {actionError && <div>{actionError}</div>}
        </div>
      )}

      {panel === 'triage' && triage && (
        <div className="rounded border border-gray-200 bg-gray-50 p-3 text-sm text-gray-700">
          {t('reuse.triageResult', {
            examined: triage.examined,
            labelled: triage.labelled,
            unchanged: triage.unchanged,
            good: triage.auto_good,
            bad: triage.auto_bad,
            useless: triage.auto_useless,
            unknown: triage.auto_unknown,
            version: triage.triage_version,
          })}
        </div>
      )}

      {panel === 'judge' && judge && (
        <div className="rounded border border-gray-200 bg-gray-50 p-3 text-sm text-gray-700">
          {t('reuse.judgeResult', {
            examined: judge.examined,
            judged: judge.judged,
            good: judge.judged_good,
            bad: judge.judged_bad,
            unclear: judge.judged_unclear,
            downgraded: judge.downgraded,
            failed: judge.failed,
          })}
          {judge.downgraded > 0 && (
            <p className="mt-1 text-amber-800">{t('reuse.downgradedNote')}</p>
          )}
        </div>
      )}

      {panel === 'stats' && stats && (
        <div className="rounded border border-gray-200 bg-white p-3">
          <h2 className="mb-2 text-sm font-medium text-gray-900">{t('reuse.statsTitle')}</h2>
          {stats.rules.length === 0 ? (
            <p className="text-sm text-gray-500">{t('reuse.statsEmpty')}</p>
          ) : (
            <table className="text-sm">
              <thead>
                <tr className="text-left text-gray-500">
                  <th className="pr-6">{t('reuse.statsRule')}</th>
                  <th className="pr-6">{t('reuse.statsConfirmed')}</th>
                  <th>{t('reuse.statsOverridden')}</th>
                </tr>
              </thead>
              <tbody>
                {stats.rules.map((rule) => (
                  <tr key={rule.rule}>
                    <td className="pr-6 font-mono text-xs">{rule.rule}</td>
                    <td className="pr-6">{rule.confirmed}</td>
                    <td className={rule.overridden > 0 ? 'font-medium text-red-700' : ''}>
                      {rule.overridden}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}

      <section className="rounded border border-gray-200 bg-white">
        <div className="flex items-center gap-3 border-b border-gray-200 px-3 py-2 text-sm">
          <button
            type="button"
            onClick={toggleAllPending}
            disabled={loading || !rows.length}
            className="text-blue-700 hover:underline disabled:opacity-50"
          >
            {t('reuse.selectPending')}
          </button>
          <select
            value={selectMode}
            disabled={loading || !rows.length}
            onChange={(e) => selectBy(e.target.value as 'all' | 'unknown' | 'judged' | 'none')}
            className="rounded border border-gray-300 px-2 py-1 text-xs text-gray-700"
            title={t('reuse.selectByHint')}
          >
            <option value="">{t('reuse.selectBy')}</option>
            <option value="all">{t('reuse.selectAll')}</option>
            <option value="unknown">{t('reuse.selectUnknown')}</option>
            <option value="judged">{t('reuse.selectJudged')}</option>
            <option value="none">{t('reuse.selectNone')}</option>
          </select>
          <button
            type="button"
            onClick={onConfirmSelected}
            disabled={selected.size === 0 || busy !== null}
            className="rounded bg-green-600 px-2 py-1 text-xs text-white disabled:opacity-40"
          >
            {t('reuse.confirmSelected', { count: selected.size })}
          </button>
          {selected.size > 0 && (
            <button
              type="button"
              onClick={onJudge}
              disabled={busy !== null}
              title={t('reuse.runJudgeSelectedHint')}
              className="rounded border border-blue-600 px-2 py-1 text-xs text-blue-700 disabled:opacity-40"
            >
              {busy === 'judge'
                ? judgeProgress
                  ? `${t('reuse.judging')} ${judgeProgress}`
                  : t('reuse.judging')
                : t('reuse.runJudgeSelected', { count: selected.size })}
            </button>
          )}
          {selected.size > 0 && stopJudgeButton('px-2 py-1 text-xs')}
          <span className="ml-auto text-gray-500">
            {Object.entries(counts)
              .map(([label, n]) => `${label}=${n}`)
              .join('  ')}
          </span>
        </div>

        {loading ? (
          <p className="p-4 text-sm text-gray-500">{t('reuse.loading')}</p>
        ) : rows.length === 0 ? (
          !listError && <p className="p-4 text-sm text-gray-500">{t('reuse.empty')}</p>
        ) : (
          <ul className="divide-y divide-gray-100">
            {rows.map((row) => (
              <li
                key={row.session_id}
                className={`px-3 py-3 ${row.auto_changed_since_decision ? 'border-l-4 border-l-amber-500 bg-amber-50' : ''}`}
              >
                <div className="flex items-start gap-3">
                  <input
                    type="checkbox"
                    className="mt-1"
                    checked={selected.has(row.session_id)}
                    onChange={() => toggle(row.session_id)}
                    title={row.human_backed ? t('reuse.alreadyDecided') : undefined}
                  />
                  <div className="min-w-0 flex-1 space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <LabelBadge label={row.effective_label} />
                      {/* Title first — a reviewer recognises the conversation by
                          its opening request, not by a UUID. The id drops to a
                          subtitle, and a tool-only transcript with no title
                          falls back to it. */}
                      {row.title ? (
                        <a
                          href={`#/atif?type=session&id=${encodeURIComponent(row.session_id)}`}
                          target="_blank"
                          rel="noreferrer"
                          title={t('reuse.openTrajectoryHint')}
                          className="truncate text-sm font-medium text-gray-900 hover:text-blue-700 hover:underline"
                        >
                          {row.title}
                        </a>
                      ) : (
                        <a
                          href={`#/atif?type=session&id=${encodeURIComponent(row.session_id)}`}
                          target="_blank"
                          rel="noreferrer"
                          title={t('reuse.untitledHint')}
                          className="truncate text-sm text-gray-500 hover:text-blue-700 hover:underline"
                        >
                          {fallbackName(row)}
                        </a>
                      )}
                      {row.is_subagent && (
                        <span className="rounded bg-gray-100 px-1.5 py-0.5 text-[10px] text-gray-500">
                          {t('reuse.subagent')}
                        </span>
                      )}
                      <span className={`text-xs ${STATE_STYLES[row.confirm_state]}`}>
                        {row.confirm_state}
                        {row.decided_by ? ` · ${row.decided_by}` : ''}
                      </span>
                    </div>

                    <div className="flex flex-wrap items-center gap-2 text-xs text-gray-400">
                      <code className="truncate font-mono">{row.session_id}</code>
                      {row.source && <span>· {row.source}</span>}
                      {row.project && <span className="truncate">· {row.project}</span>}
                      {row.started_at && <span>· {row.started_at}</span>}
                    </div>

                    <p className="text-xs text-gray-600">
                      {t('reuse.metrics', {
                        steps: row.n_steps,
                        turns: row.n_user_turns,
                        tools: row.n_tool_calls,
                        findings: row.n_findings,
                      })}
                    </p>

                    {/* Both verdicts stay visible: comparing them is how a
                        misfiring rule gets noticed. */}
                    <p className="text-xs text-gray-500">
                      <span className="font-medium">{t('reuse.rulesSaid')}</span>{' '}
                      {row.auto_label} — {row.auto_reason}
                      {row.auto_rules.length > 0 && (
                        <span className="ml-1 font-mono">[{row.auto_rules.join(', ')}]</span>
                      )}
                    </p>
                    {row.llm_label && (
                      <p className="text-xs text-gray-500">
                        <span className="font-medium">{t('reuse.modelSaid')}</span>{' '}
                        {row.llm_label} — {row.llm_reason}
                        {row.llm_cited_steps && row.llm_cited_steps.length > 0 && (
                          <span className="ml-1 font-mono">
                            step {row.llm_cited_steps.join(', ')}
                          </span>
                        )}
                        {row.llm_downgraded && (
                          <span className="ml-1 text-amber-700">
                            {t('reuse.modelDowngraded')}
                          </span>
                        )}
                      </p>
                    )}
                    {row.auto_changed_since_decision && (
                      <p className="text-xs text-amber-800">{t('reuse.autoChanged')}</p>
                    )}
                  </div>

                  <div className="flex shrink-0 items-center gap-1">
                    <button
                      type="button"
                      onClick={() => onDecide(row)}
                      disabled={busy !== null}
                      className="rounded border border-green-600 px-2 py-1 text-xs text-green-700 disabled:opacity-40"
                    >
                      {t('reuse.confirm')}
                    </button>
                    {ASSIGNABLE_LABELS.map((label) => (
                      <button
                        key={label}
                        type="button"
                        onClick={() => onDecide(row, label)}
                        disabled={busy !== null}
                        className={`rounded border px-2 py-1 text-xs disabled:opacity-40 ${LABEL_STYLES[label]}`}
                      >
                        {label}
                      </button>
                    ))}
                    <button
                      type="button"
                      onClick={() => onRejudge(row)}
                      disabled={busy !== null}
                      title={t('reuse.rejudgeHint')}
                      className="rounded border border-blue-600 px-2 py-1 text-xs text-blue-700 disabled:opacity-40"
                    >
                      {busy === `rejudge:${row.session_id}` ? t('reuse.judging') : t('reuse.rejudge')}
                    </button>
                  </div>
                </div>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
};

export default ReuseLabelsPage;
