import React, { useEffect, useMemo, useState } from 'react';
import {
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ReferenceArea,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';

import { useI18n, useLocaleTag } from '../i18n';
import {
  ApiRequestError,
  fetchSessionResources,
  SessionResourceTimeline,
} from '../utils/apiClient';

interface SessionResourceChartProps {
  sessionId: string;
  startNs?: number;
  endNs?: number;
}

interface ChartPoint {
  timestampMs: number;
  cpuPercent: number;
  memoryMb: number;
}

const DEFAULT_PHASE_COLOR = '#e5e7eb';

const phaseColors: Record<SessionResourceTimeline['phases'][number]['kind'], string> = {
  llm: '#dbeafe',
  tool_call: '#ddd6fe',
  idle: '#fb923c',
};

function getPhaseColor(kind: string): string {
  return Object.prototype.hasOwnProperty.call(phaseColors, kind)
    ? phaseColors[kind as keyof typeof phaseColors]
    : DEFAULT_PHASE_COLOR;
}

/** Process-level resource context for a Session, summed across associated PIDs. */
export const SessionResourceChart: React.FC<SessionResourceChartProps> = ({
  sessionId,
  startNs,
  endNs,
}) => {
  const { t } = useI18n();
  const locale = useLocaleTag();
  const [timeline, setTimeline] = useState<SessionResourceTimeline | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setTimeline(null);
    setLoading(true);
    setError(null);
    fetchSessionResources(sessionId, startNs, endNs)
      .then((value) => {
        if (!cancelled) setTimeline(value);
      })
      .catch((reason: unknown) => {
        if (cancelled) return;
        setTimeline(null);
        if (reason instanceof ApiRequestError && reason.status === 404) {
          return;
        }
        setError(reason instanceof Error ? reason.message : String(reason));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, startNs, endNs]);

  const points = useMemo<ChartPoint[]>(() => {
    const buckets = new Map<
      number,
      Map<number, { cpuSum: number; memoryMbSum: number; count: number }>
    >();
    for (const sample of timeline?.samples ?? []) {
      // Sampling is once per second; bucket nearby per-PID observations so a
      // multi-process Agent is presented as one process-group total without
      // double-counting a single PID whose samples land in the same second.
      const timestampMs = Math.round(sample.timestamp_ns / 1_000_000_000) * 1_000;
      let byPid = buckets.get(timestampMs);
      if (!byPid) {
        byPid = new Map();
        buckets.set(timestampMs, byPid);
      }
      const memoryMb = sample.memory_bytes / 1024 / 1024;
      const pidTotals = byPid.get(sample.pid);
      if (pidTotals) {
        pidTotals.cpuSum += sample.cpu_percent;
        pidTotals.memoryMbSum += memoryMb;
        pidTotals.count += 1;
      } else {
        byPid.set(sample.pid, {
          cpuSum: sample.cpu_percent,
          memoryMbSum: memoryMb,
          count: 1,
        });
      }
    }
    return Array.from(buckets.entries())
      .sort(([left], [right]) => left - right)
      .map(([timestampMs, byPid]) => {
        let cpuPercent = 0;
        let memoryMb = 0;
        for (const pidTotals of byPid.values()) {
          cpuPercent += pidTotals.cpuSum / pidTotals.count;
          memoryMb += pidTotals.memoryMbSum / pidTotals.count;
        }
        return { timestampMs, cpuPercent, memoryMb };
      });
  }, [timeline]);

  if (loading) {
    return <div className="py-4 text-sm text-gray-400">{t('cl.loadingResources')}</div>;
  }
  if (error) {
    return <div className="py-4 text-sm text-red-500">⚠️ {error}</div>;
  }
  if (!timeline || points.length === 0) {
    return <div className="py-4 text-sm text-gray-400">{t('cl.noResourceData')}</div>;
  }

  return (
    <div className="py-4">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold text-gray-700">{t('cl.resourceTimeline')}</h3>
          <p className="text-xs text-gray-400">{t('cl.resourceTimelineHint')}</p>
        </div>
        <div className="flex gap-3 text-xs text-gray-500">
          <span><span className="mr-1 inline-block h-2 w-3 rounded bg-blue-100" />{t('cl.llmPhase')}</span>
          <span><span className="mr-1 inline-block h-2 w-3 rounded bg-violet-200" />{t('cl.toolCallPhase')}</span>
          <span><span className="mr-1 inline-block h-2 w-3 rounded bg-orange-400" />{t('cl.idlePhase')}</span>
        </div>
      </div>
      <ResponsiveContainer width="100%" height={240}>
        <LineChart data={points} margin={{ top: 8, right: 24, left: 8, bottom: 4 }}>
          <CartesianGrid strokeDasharray="3 3" stroke="#e5e7eb" />
          <XAxis
            dataKey="timestampMs"
            type="number"
            domain={['dataMin', 'dataMax']}
            tickFormatter={(value: number) => new Date(value).toLocaleTimeString(locale)}
          />
          <YAxis yAxisId="cpu" tickFormatter={(value: number) => `${value.toFixed(0)}%`} />
          <YAxis
            yAxisId="memory"
            orientation="right"
            tickFormatter={(value: number) => `${value.toFixed(0)} MB`}
          />
          <Tooltip
            labelFormatter={(value: number) => new Date(value).toLocaleString(locale)}
            formatter={(value: number, name: string) => [
              name === t('cl.cpuUsage') ? `${value.toFixed(1)}%` : `${value.toFixed(1)} MB`,
              name,
            ]}
          />
          <Legend />
          {timeline.phases.map((phase, index) => (
            <ReferenceArea
              key={`${phase.kind}-${phase.start_timestamp_ns}-${index}`}
              yAxisId="cpu"
              ifOverflow="hidden"
              x1={phase.start_timestamp_ns / 1_000_000}
              x2={phase.end_timestamp_ns / 1_000_000}
              fill={getPhaseColor(phase.kind)}
              fillOpacity={phase.kind === 'idle' ? 0.3 : 0.55}
              strokeOpacity={0}
            />
          ))}
          <Line
            yAxisId="cpu"
            type="monotone"
            dataKey="cpuPercent"
            name={t('cl.cpuUsage')}
            stroke="#2563eb"
            dot={false}
            isAnimationActive={false}
          />
          <Line
            yAxisId="memory"
            type="monotone"
            dataKey="memoryMb"
            name={t('cl.memoryUsage')}
            stroke="#16a34a"
            dot={false}
            isAnimationActive={false}
          />
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
};
