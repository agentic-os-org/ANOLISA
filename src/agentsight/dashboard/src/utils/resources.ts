import { API_BASE, apiFetch } from './apiClient';

export interface Transition {
  kind: 'sustained_disk_write' | 'disk_write_budget' | 'sustained_cpu' | 'manual_file_diagnosis';
  state: 'triggered' | 'recovered';
  request_id?: string;
  bytes_per_second?: number;
  threshold_bytes_per_second?: number;
  delta?: { write_bytes: number };
  threshold_bytes?: number;
  cpu_percent?: number;
  threshold_percent?: number;
}

interface HotFile {
  device: string;
  inode: number;
  inode_text?: string;
  basename: string;
  path_suffix?: string;
  written_bytes: number;
  write_calls: number;
  empty_starts: number;
}

export interface Observation {
  pid: number;
  agent_name: string | null;
  process_start_ticks: number;
  timestamp_ns: number;
  events: Transition[];
  file_diagnosis?: {
    status: 'pending' | 'complete' | 'partial' | 'busy' | 'unavailable' | 'cancelled' | 'cooldown';
    trigger_ns?: number;
    elapsed_ms?: number;
    map_drops?: number;
    writev?: boolean;
    files_observed?: number;
    top_files?: HotFile[];
    method?: 'writable_fd_snapshots';
    candidate_files?: { device: string; inode_text: string; path_suffix: string; mtime_changes: number }[];
    truncated?: boolean;
  };
}

export interface TrendPoint {
  window_start_ms?: number | null;
  sample_count?: number;
  time_ms: number;
  write_bps: number | null;
  cpu_percent: number | null;
}

export const observationLimit = 200;

export function fetchAnomalies(hours: number, signal: AbortSignal) {
  const end = Date.now();
  const query = new URLSearchParams({
    start_ns: String((end - hours * 3600000) * 1e6),
    end_ns: String(end * 1e6),
    limit: String(observationLimit),
  });
  return apiFetch<{ observations: Observation[] }>(`${API_BASE}/api/metrics/resource-anomalies?${query}`, { signal });
}

export type ResourceTarget = Pick<Observation,'pid'|'agent_name'|'process_start_ticks'>;

export function fetchTargets(signal: AbortSignal) {
  return apiFetch<{targets:ResourceTarget[]}>(`${API_BASE}/api/metrics/resource-targets`, {signal});
}

export function requestDiagnosis(row: ResourceTarget, signal?: AbortSignal) {
  return apiFetch<{ request_id: string }>(`${API_BASE}/api/metrics/file-diagnosis`, {
    method: 'POST', signal, headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({pid: row.pid, process_start_ticks: row.process_start_ticks}),
  });
}

export function fetchTrend({ pid, process_start_ticks, timestamp_ns }: Pick<Observation, 'pid' | 'process_start_ticks' | 'timestamp_ns'>, signal: AbortSignal) {
  const query = new URLSearchParams({
    pid: String(pid),
    process_start_ticks: String(process_start_ticks),
    start_ns: String(Math.max(0, timestamp_ns - 120e9)),
    end_ns: String(timestamp_ns + 120e9),
  });
  return apiFetch<{ points: TrendPoint[] }>(`${API_BASE}/api/metrics/resource-trend?${query}`, { signal });
}

/** Preserve the server's newest-first order while separating reused PIDs. */
export function groupProcesses(rows: Observation[]) {
  const groups = new Map<string, Observation[]>();
  for (const row of rows) {
    const key = `${row.pid}-${row.process_start_ticks}`;
    const group = groups.get(key);
    if (group) group.push(row);
    else groups.set(key, [row]);
  }
  return Array.from(groups, ([id, history]) => ({ id, history }));
}

/** Recharts otherwise joins the two sides of a gap in collection. */
export function withGaps(points: TrendPoint[]) {
  const result: TrendPoint[] = [];
  for (const point of points) {
    const last = result[result.length - 1];
    if (last && (point.window_start_ms ?? point.time_ms) - last.time_ms > 5000) {
      result.push({ time_ms: last.time_ms + 1, write_bps: null, cpu_percent: null });
    }
    result.push(point);
  }
  return result;
}

export function bytes(value?: number): string {
  if (value == null) return '—';
  const unit = Math.min(4, Math.floor(Math.log2(Math.max(value, 1)) / 10));
  return `${Number((value / 1024 ** unit).toFixed(2))} ${['B', 'KiB', 'MiB', 'GiB', 'TiB'][unit]}`;
}
