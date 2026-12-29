import React, { useEffect, useState } from 'react';
import {
  Area, AreaChart, CartesianGrid, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis,
} from 'recharts';
import { useI18n, useLocaleTag } from '../i18n';
import { bytes, fetchTrend, Observation, Transition, TrendPoint, withGaps } from '../utils/resources';

function values(event: Transition) {
  switch (event.kind) {
    case 'sustained_disk_write':
      return [bytes(event.bytes_per_second) + '/s', bytes(event.threshold_bytes_per_second) + '/s'];
    case 'disk_write_budget':
      return [bytes(event.delta?.write_bytes), bytes(event.threshold_bytes)];
    case 'manual_file_diagnosis':
      return [];
    case 'sustained_cpu':
      return [event.cpu_percent?.toFixed(1) + '%', event.threshold_percent + '%'];
  }
}

export function EventSummary({ row }: { row: Observation }) {
  const { t } = useI18n();
  return <div className="flex flex-wrap gap-3">
    {row.events.map(event => {
      const [actual, threshold] = values(event);
      return <div key={event.kind} className="flex flex-wrap items-center gap-2 text-sm">
        <span className={'rounded px-2 py-1 text-xs font-medium ' + (event.state === 'triggered'
          ? 'bg-amber-50 text-amber-800' : 'bg-emerald-50 text-emerald-700')}>
          {t(`res.${event.kind}`)} · {t(`res.${event.state}`)}
        </span>
        <strong className="text-gray-900">{actual}</strong>
        {threshold && <span className="text-xs text-gray-500">{t('res.threshold', { n: threshold })}</span>}
      </div>;
    })}
  </div>;
}

type TrendSelection = Pick<Observation, 'pid' | 'process_start_ticks' | 'timestamp_ns'> & Partial<Pick<Observation, 'events'>>;

export function ResourceTrend({ row }: { row: TrendSelection }) {
  const { t } = useI18n();
  const locale = useLocaleTag();
  const [cpu, setCpu] = useState(row.events?.every(e => e.kind === 'sustained_cpu') ?? false);
  const [retry, setRetry] = useState(0);
  // Scope both success and failure to the window before the next effect runs.
  const key = `${row.pid}:${row.process_start_ticks}:${row.timestamp_ns}:${retry}`;
  const [result, setResult] = useState<{ key: string; points: TrendPoint[] | null }>();
  const points = result?.key === key ? result.points : undefined;

  useEffect(() => {
    const controller = new AbortController();
    fetchTrend(row, controller.signal).then(({ points }) => {
      if (!controller.signal.aborted) setResult({ key, points: withGaps(points) });
    }).catch(() => {
      if (!controller.signal.aborted) setResult({ key, points: null });
    });
    return () => controller.abort();
  }, [row, key]);

  const metric = cpu ? 'cpu_percent' : 'write_bps';
  const samples = points?.flatMap(p => p[metric] ?? []) ?? [];
  const format = (value: number) => cpu ? Number(value.toFixed(1)) + '%' : bytes(value) + '/s';
  const time = (ms: number) => new Date(ms).toLocaleTimeString(locale, { hour12: false });
  const at = Math.round(row.timestamp_ns / 1e6);
  return <div className="border-t border-gray-100 p-4 sm:p-5">
    <div className="flex flex-wrap items-center gap-3 mb-4">
      <h2 className="font-semibold text-gray-900">{t(row.events ? 'res.trend' : 'res.recentTrend')}</h2>
      <div className="flex rounded-lg bg-gray-100 p-1 text-xs font-medium">
        {[false, true].map(flag => <button key={String(flag)} aria-pressed={flag === cpu}
          className={'rounded-md px-3 py-1 ' + (flag === cpu ? 'bg-white shadow-sm text-blue-700' : 'text-gray-500')}
          onClick={() => setCpu(flag)}>{flag ? 'CPU' : t('res.write')}</button>)}
      </div>
      {samples.length > 0 && <span className="ml-auto text-sm font-medium text-blue-700">
        {t('res.peak', { n: format(Math.max(...samples)) })}
      </span>}
    </div>
    {points === null ? <div role="alert" className="text-sm text-red-700">
      {t('res.trendError')} <button className="underline" onClick={() => setRetry(n => n + 1)}>{t('common.retry')}</button>
    </div> : !samples.length ? <div className={'text-center text-sm text-gray-500 ' +
      (points ? 'py-8' : 'flex h-[210px] items-center justify-center')}>
      {points ? t('res.noTrend') : t('app.loading')}
    </div> : <ResponsiveContainer width="100%" height={210}>
      <AreaChart data={points} margin={{ top: 16, right: 32, bottom: 0, left: 0 }}>
        <defs>
          <linearGradient id="writeFill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#2563eb" stopOpacity={0.24} />
            <stop offset="100%" stopColor="#2563eb" stopOpacity={0.02} />
          </linearGradient>
        </defs>
        <CartesianGrid vertical={false} strokeDasharray="4 4" stroke="#e5e7eb" />
        <XAxis dataKey="time_ms" type="number" domain={[at - 120000, at + 120000]}
          ticks={[-2, -1, 0, 1, 2].map(n => at + n * 60000)} tickFormatter={time}
          tick={{ fontSize: 11, fill: '#6b7280' }} tickLine={false} axisLine={false} />
        <YAxis tickFormatter={format} width={86} tick={{ fontSize: 11, fill: '#6b7280' }} tickLine={false} axisLine={false} />
        <Tooltip labelFormatter={time} formatter={(value: number) => format(value)} />
        <Area dataKey={metric} name={cpu ? 'CPU' : t('res.write')} type="linear"
          fill="url(#writeFill)" stroke="#2563eb" strokeWidth={2} dot={samples.length === 1} isAnimationActive={false} />
        {row.events && <ReferenceLine x={at} stroke="#d97706" strokeDasharray="4 3"
          label={{ value: t('res.point'), position: 'top', fontSize: 11, fill: '#b45309' }} />}
      </AreaChart>
    </ResponsiveContainer>}
    {points?.some(p => (p.sample_count ?? 1) > 1) && <p className="text-xs text-gray-500">{t('res.minuteMeans')}</p>}
  </div>;
}

export function HotFiles({ row, previous }: { row: Observation; previous?: () => void }) {
  const { t } = useI18n();
  const report = row.file_diagnosis;
  if (report?.method === 'writable_fd_snapshots') {
    return <section className="rounded-xl border bg-white p-5">
      <h2 className="font-semibold">{t('res.candidates')}</h2>
      <p className="my-2 text-sm text-gray-600">{t('res.snapshotNote')}</p>
      {report.truncated && <p>{t('res.snapshotLimit')}</p>}
      {report.candidate_files?.length ? <ul className="divide-y">
        {report.candidate_files.map(f => <li className="py-2" key={f.device + '-' + f.inode_text}>
          <code className="break-all">{f.path_suffix}</code>
          <span className="ml-3 text-sm">{t('res.changed', {n:f.mtime_changes})}</span>
        </li>)}</ul> : <p>{t('res.noCandidates')}</p>}
    </section>;
  }
  const files = report?.top_files ?? [];
  const status = report?.status;
  const finished = status === 'complete' || status === 'partial';
  const stale = status === 'pending' && Date.now() - row.timestamp_ns / 1e6 > 60000;
  return <section className="rounded-xl border border-gray-200 bg-white p-4 sm:p-5">
    <div className="mb-3 flex flex-wrap items-center gap-3">
      <h2 className="font-semibold text-gray-900">{t('res.files')}</h2>
      {report && finished && <span className="text-xs text-gray-500">
        {t('res.metadata', { n: report.files_observed ?? files.length, s: Math.round((report.elapsed_ms ?? 0) / 1000) })}
      </span>}
    </div>
    {report && status === 'partial' && <p className="mb-2 text-sm text-amber-700">
      {t('res.partial', { n: report.map_drops ?? 0 })}{report.writev === false && ' · ' + t('res.noVector')}
    </p>}
    {files.length === 0 ? <div role="status" className="text-sm text-gray-500">
      {finished ? t('res.noWrites') : !status ? t('res.absent') : stale ? t('res.stale') : t(`res.${status}`)}
      {previous && <button onClick={previous} className="ml-2 text-blue-700 underline">{t('res.previous')}</button>}
    </div> : <>
      <div className="overflow-x-auto">
        <table className="w-full text-right text-sm tabular-nums">
          <thead className="hidden sm:table-header-group text-xs text-gray-500 bg-gray-50 whitespace-nowrap"><tr>
            <th className="p-2 text-left">{t('res.path')}</th>
            <th className="p-2">{t('res.bytes')}</th>
            <th className="p-2">{t('res.calls')}</th>
            <th className="p-2">{t('res.starts')}</th>
          </tr></thead>
          <tbody className="divide-y divide-gray-100">
            {files.map(file => <tr key={file.device + '-' + (file.inode_text ?? file.inode)} className="grid grid-cols-3 items-start pb-2 sm:table-row text-gray-800">
              <td className="col-span-3 text-left sm:px-2 py-3 min-w-44">
                <div className="font-mono text-xs break-all">{file.path_suffix || file.basename || '—'}</div>
                <div className="text-xs text-gray-500 mt-1">{file.device} · inode {file.inode_text ?? file.inode}</div>
              </td>
              <td className="text-left sm:text-right sm:p-2 whitespace-nowrap font-medium sm:min-w-28">
                <span className="block sm:hidden text-xs text-gray-500">{t('res.bytes')}</span>
                {bytes(file.written_bytes)}
                <div className="mt-1 h-1 rounded-full bg-gray-100">
                  <div className="h-full rounded-full bg-blue-500" style={{ width: 100 * file.written_bytes / files[0].written_bytes + '%' }} />
                </div>
              </td>
              <td className="sm:p-2">
                <span className="block sm:hidden text-xs text-gray-500">{t('res.calls')}</span>
                {file.write_calls}
              </td>
              <td className="sm:p-2">
                <span className="block sm:hidden text-xs text-gray-500">{t('res.starts')}</span>
                <span className={file.empty_starts > 1 ? 'text-amber-700 font-semibold' : ''}>{file.empty_starts}</span>
              </td>
            </tr>)}
          </tbody>
        </table>
      </div>
      <p className="mt-3 text-xs text-gray-500">{t('res.hint')}</p>
    </>}
  </section>;
}
