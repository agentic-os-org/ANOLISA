import React, { useEffect, useMemo, useState } from 'react';
import { EventSummary, HotFiles, ResourceTrend } from '../components/ResourceEvidence';
import { useI18n, useLocaleTag } from '../i18n';
import { ApiRequestError } from '../utils/apiClient';
import { formatNsCompact } from '../utils/datetime';
import { fetchAnomalies, requestDiagnosis, fetchTargets, ResourceTarget, groupProcesses, Observation, observationLimit } from '../utils/resources';

export const ResourceAnomaliesPage: React.FC = () => {
  const { t } = useI18n();
  const locale = useLocaleTag();
  const [hours, setHours] = useState(24);
  const [search, setSearch] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [rows, setRows] = useState<Observation[]>();
  const [failure, setFailure] = useState<'res.storage' | 'res.error'>();
  const [loading, setLoading] = useState(false);
  const [selection, select] = useState<{ id: string; time?: number }>();

  const [targets,setTargets] = useState<ResourceTarget[]>([]);
  const [showTrend, setShowTrend] = useState(false);
  const [picked,pick] = useState('');
  const [request, setRequest] = useState<{group: string; id?: string; until: number}>();
  const [notice, setNotice] = useState<string>();
  useEffect(() => {
    if (!request?.id) return;
    const match = rows?.find(r => r.events.some(e => e.request_id === request.id));
    if (match) {
      select({ id: request.group, time: match.timestamp_ns });
      setRequest(undefined);
      return;
    }
    if (Date.now() > request.until) {
      setNotice(t('res.expired'));
      setRequest(undefined);
      return;
    }
    const timer = window.setTimeout(() => setRefresh(n => n + 1), 1500);
    return () => window.clearTimeout(timer);
  }, [request, rows, refresh, t]);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    Promise.all([fetchAnomalies(hours, controller.signal), fetchTargets(controller.signal)]).then(([{ observations }, { targets }]) => {
      if (!controller.signal.aborted) setTargets(targets);
      if (controller.signal.aborted) return;
      setFailure(undefined);
      setRows(observations);
    }).catch(error => {
      if (!controller.signal.aborted) {
        setFailure(error instanceof ApiRequestError && error.status === 503 ? 'res.storage' : 'res.error');
      }
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [hours, refresh]);

  // Refresh only while a recent diagnosis is outstanding. Orphaned pending
  // records from an interrupted collector must never cause endless polling.
  useEffect(() => {
    if (loading || failure || !rows?.some(row => row.file_diagnosis?.status === 'pending'
      && Math.abs(Date.now() - row.timestamp_ns / 1e6) < 60000)) return;
    const timer = window.setTimeout(() => setRefresh(n => n + 1), 5000);
    return () => window.clearTimeout(timer);
  }, [rows, loading, failure]);

  const processes = useMemo(() => groupProcesses(rows ?? []).filter(({ history: [last] }) =>
    ((last.agent_name ?? '') + ' ' + last.pid).toLowerCase().includes(search.trim().toLowerCase())
  ), [rows, search]);
  const group = processes.find(p => p.id === selection?.id) ?? processes[0];
  const history = group?.history ?? [];
  const row = history.find(r => group.id === selection?.id && r.timestamp_ns === selection?.time)
    ?? history.find(r => r.events.some(e => e.state === 'triggered')) ?? history[0];
  const previous = history.find(r => {
    if (!r.file_diagnosis || r.timestamp_ns >= row.timestamp_ns) return false;
    if (row.file_diagnosis) return r.timestamp_ns === row.file_diagnosis.trigger_ns;
    return row.events.some(e => e.kind !== 'sustained_cpu' && e.state === 'recovered' &&
      r.events.some(trigger => trigger.kind === e.kind && trigger.state === 'triggered'));
  });
  const target = targets.find(p => p.pid + '-' + p.process_start_ticks === picked)
    ?? targets.find(p => p.pid === row?.pid && p.process_start_ticks === row.process_start_ticks) ?? targets[0];
  // A refresh also replaces the targets list. Keep one window for the same process.
  const { pid, process_start_ticks } = target ?? {};
  const trendTarget = useMemo(() => pid !== undefined && process_start_ticks !== undefined && ({
    pid,
    process_start_ticks,
    timestamp_ns: (Date.now() - 120000) * 1e6,
  }), [pid, process_start_ticks, refresh, showTrend]);
  const control = 'bg-white text-sm text-gray-700 rounded-lg border border-gray-200 px-3 py-2';
  const primary = (r: Observation) => r.events.find(e => e.state === 'triggered') ?? r.events[0];

  return <div className="max-w-screen-xl mx-auto px-3 sm:px-6 py-6 text-gray-800">
    <header className="flex flex-wrap items-center gap-3 mb-5">
      <h1 className="mr-auto text-2xl font-bold text-gray-900">{t('nav.resources')}</h1>
      <select className={control} aria-label={t('res.period')} value={hours} onChange={e => {
        setRows(undefined);
        select(undefined);
        setFailure(undefined);
        setHours(Number(e.target.value));
      }}>
        <option value={1}>{t('common.last1h')}</option>
        <option value={24}>{t('common.last24h')}</option>
        <option value={168}>{t('common.last7d')}</option>
      </select>
      <button className={control + ' hover:bg-blue-50 disabled:opacity-60'} disabled={loading}
        onClick={() => setRefresh(n => n + 1)}>{t('common.refresh')}</button>
    </header>
    <div className="flex flex-wrap items-center gap-2 mb-4">
      <select aria-label={t('res.targets')} className={control} value={target ? target.pid + '-' + target.process_start_ticks : ''} onChange={e=>pick(e.target.value)}>
        {!targets.length && <option value="">{t('res.noTargets')}</option>}
        {targets.map(p=><option key={p.pid} value={p.pid+'-'+p.process_start_ticks}>{p.agent_name} · PID {p.pid}</option>)}
      </select>
        <button className={control + ' disabled:opacity-60'} disabled={!!request || !target}
          onClick={async () => {
            if (!target) return;
            setNotice(undefined);
            const pending = {group: target.pid + "-" + target.process_start_ticks, until: Date.now() + 15000};
            setRequest(pending);
            try {
              const result = await requestDiagnosis(target);
              setRequest({...pending, id: result.request_id});
              setRefresh(n => n + 1);
            } catch (error) {
              setRequest(undefined);
              setNotice(t(error instanceof ApiRequestError && error.status === 409 ? 'res.notReady' : 'res.error'));
            }
          }}>{t(request ? 'res.queued' : 'res.request')}</button>
        {target && <button className={control} aria-expanded={showTrend} onClick={() => setShowTrend(v => !v)}>
          {t(showTrend ? 'res.hideRecent' : 'res.recentTrend')}</button>}
        {notice && <p role="alert">{notice}</p>}
    </div>
    {showTrend && trendTarget && <section className="rounded-xl border bg-white mb-4">
      <ResourceTrend key={trendTarget.pid + '-' + trendTarget.process_start_ticks} row={trendTarget} />
    </section>}
    {failure && <p role="alert" className="mb-4 rounded-lg bg-red-50 text-red-800 p-4 text-sm">{t(failure)}</p>}
    {!rows?.length ? !failure && <p role="status" className="rounded-xl border bg-white text-center p-10 text-sm text-gray-600">
      {rows ? t('res.empty') : t('app.loading')}
    </p> : <div className="grid gap-5 lg:grid-cols-[310px_minmax(0,1fr)] items-start">
      <aside className="bg-white border border-gray-200 rounded-xl overflow-hidden">
        <div className="p-4">
          <h2 className="font-semibold mb-3">{t('res.processes')} <span className="text-blue-700 ml-1">{processes.length}</span></h2>
          <input type="search" className={control + ' w-full'} placeholder={t('res.search')} aria-label={t('res.search')}
            value={search} onChange={e => setSearch(e.target.value)} />
          {rows.length === observationLimit && <p className="mt-2 text-xs text-gray-500">{t('res.limit', { n: rows.length })}</p>}
        </div>
        <div className="max-h-56 lg:max-h-[65vh] overflow-y-auto">
          {processes.map(({ id, history: [last] }) => <button key={id} aria-pressed={id === group.id}
            onClick={() => {select({ id }); pick(id);}}
            className={'block w-full p-4 border-t border-l-[3px] border-t-gray-100 text-left ' +
              (id === group.id ? 'border-l-blue-600 bg-blue-50' : 'border-l-transparent hover:bg-gray-50')}>
            <div className="flex items-center justify-between gap-2 mb-2">
              <span className="font-semibold truncate">{last.agent_name || '—'}</span>
              <span className="text-xs font-mono shrink-0 text-gray-600">PID {last.pid}</span>
            </div>
            <div className="flex flex-wrap justify-between gap-1 text-xs">
              <span className={primary(last).state === 'triggered' ? 'text-amber-800' : 'text-emerald-700'}>
                {t(`res.${primary(last).kind}`)} · {t(`res.${primary(last).state}`)}
              </span>
              <time className="text-gray-500">{formatNsCompact(last.timestamp_ns, locale)}</time>
            </div>
          </button>)}
          {!processes.length && <p className="p-5 text-center text-gray-500 text-sm">{t('res.none')}</p>}
        </div>
      </aside>
      {row && <div className="min-w-0 space-y-5">
        <section className="bg-white border border-gray-200 rounded-xl">
          <div className="p-4 sm:p-5 space-y-3">
            <div className="flex items-center flex-wrap gap-2">
              <h2 className="font-semibold text-lg break-all">{row.agent_name || '—'}</h2>
              <span className="font-mono text-xs rounded bg-gray-100 px-2 py-1 text-gray-600 mr-auto">PID {row.pid}</span>
              <select className={control + ' max-w-full'} aria-label={t('res.history')} value={row.timestamp_ns}
                onChange={e => select({ id: group.id, time: Number(e.target.value) })}>
                {history.map(r => <option key={r.timestamp_ns} value={r.timestamp_ns}>
                  {formatNsCompact(r.timestamp_ns, locale)} · {t(`res.${primary(r).kind}`)} · {t(`res.${primary(r).state}`)}
                </option>)}
              </select>
            </div>
            <EventSummary row={row} />
          </div>
          <ResourceTrend key={group.id + '-' + row.timestamp_ns} row={row} />
        </section>
        <HotFiles row={row} previous={previous ? () => select({ id: group.id, time: previous.timestamp_ns }) : undefined} />
      </div>}
    </div>}
  </div>;
};
