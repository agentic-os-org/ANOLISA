import type { SessionSummary, TrajectorySummary } from './apiClient';

export type SessionSource = 'ebpf' | 'log';

/** One row in the unified session list, merged from both data sources. */
export interface MergedSession {
  session_id: string;
  sources: SessionSource[];
  agent_name: string | null;
  project: string | null;
  model: string | null;
  /** eBPF conversation count or log-collected step count. */
  count: number;
  input_tokens: number | null;
  output_tokens: number | null;
  /** First user message preview (≤ 200 chars). */
  first_message: string | null;
  /** Latest user message preview (≤ 200 chars). */
  last_message: string | null;
  /** Last activity in epoch milliseconds (null when unknown). */
  last_active_ms: number | null;
  /** Number of subagent trajectories spawned by this session. */
  subagent_count: number;
}

/** Trailing 36-char UUID of a Codex rollout stem (`rollout-<ts>-<uuid>`). */
const TRAILING_UUID_RE =
  /^rollout-.+-([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$/;

function isCodexTrajectory(t: TrajectorySummary): boolean {
  return t.source == null || t.source === 'codex';
}

function codexRolloutUuid(stem: string): string | undefined {
  if (stem.includes(':subagent:')) return undefined;
  const uuid = TRAILING_UUID_RE.exec(stem)?.[1];
  return uuid && uuid !== stem ? uuid : undefined;
}

/** Parent of a child trajectory, whether encoded in its ID or stored by its converter. */
function collectedParentId(t: TrajectorySummary): string | null {
  const idx = t.session_id.lastIndexOf(':subagent:');
  if (idx > 0) return t.session_id.slice(0, idx);
  const parent = t.parent_session_id?.trim();
  return parent ? parent : null;
}

/**
 * Merge eBPF-captured sessions with log-collected trajectories by session_id.
 * Qoder sessions share the same UUID across both sources; on overlap, tokens /
 * model / count come from the eBPF side and project / source from the log side.
 */
export function mergeSessions(
  ebpf: SessionSummary[] = [],
  logs: TrajectorySummary[] = [],
): MergedSession[] {
  const ebpfRows = Array.isArray(ebpf) ? ebpf : [];
  const logRows = Array.isArray(logs) ? logs : [];
  const logSessionIds = new Set(logRows.map((row) => row.session_id));
  const exactParentIds = new Set<string>();
  const rolloutStemsByUuid = new Map<string, Set<string>>();

  // Match TrajectoryStore::get_captured_session_subagents: exact collected IDs
  // take precedence, non-Codex rows are never rollout aliases, and multiple
  // distinct Codex rollout stems for the same UUID are ambiguous and stay separate.
  for (const t of logRows) {
    const stem = t.is_subagent ? collectedParentId(t) : t.session_id;
    if (!stem) continue;
    exactParentIds.add(stem);
    if (!isCodexTrajectory(t)) continue;
    const uuid = codexRolloutUuid(stem);
    if (!uuid) continue;
    let stems = rolloutStemsByUuid.get(uuid);
    if (!stems) {
      stems = new Set();
      rolloutStemsByUuid.set(uuid, stems);
    }
    stems.add(stem);
  }

  const aliasUuidForStem = (stem: string, row: TrajectorySummary): string | undefined => {
    if (!isCodexTrajectory(row)) return undefined;
    const uuid = codexRolloutUuid(stem);
    if (!uuid || exactParentIds.has(uuid)) return undefined;
    return rolloutStemsByUuid.get(uuid)?.size === 1 ? uuid : undefined;
  };

  const byId = new Map<string, MergedSession>();
  const lastPreviewMsById = new Map<string, number | null>();
  const parentByChild = new Map<string, string>();
  const mergedIds = new Map<string, string>();

  // Count subagents per parent session. A subagent's session_id follows the
  // composite form "<parent>:subagent:<child>"; tally by the parent prefix.
  // A Codex parent captured only by eBPF is keyed by the bare trailing UUID
  // while its children carry the full rollout stem, so tally under that alias
  // too when it resolves uniquely — an eBPF-only parent row must still show
  // its child count.
  const subagentCount = new Map<string, number>();
  for (const t of logRows) {
    if (!t.is_subagent) continue;
    const parent = collectedParentId(t);
    if (parent) {
      subagentCount.set(parent, (subagentCount.get(parent) ?? 0) + 1);
      const parentUuid = aliasUuidForStem(parent, t);
      if (parentUuid) {
        subagentCount.set(parentUuid, (subagentCount.get(parentUuid) ?? 0) + 1);
      }
    }
  }

  for (const s of ebpfRows) {
    const lastSeenMs = s.last_seen_ns > 0 ? Math.floor(s.last_seen_ns / 1_000_000) : null;
    lastPreviewMsById.set(s.session_id, s.last_user_query?.trim() ? lastSeenMs : null);
    byId.set(s.session_id, {
      session_id: s.session_id,
      sources: ['ebpf'],
      agent_name: s.agent_name,
      project: null,
      model: s.model,
      count: s.conversation_count,
      input_tokens: s.total_input_tokens,
      output_tokens: s.total_output_tokens,
      first_message: s.first_user_query ?? null,
      last_message: s.last_user_query ?? null,
      last_active_ms: lastSeenMs,
      subagent_count: subagentCount.get(s.session_id) ?? 0,
    });
  }

  for (const t of logRows) {
    if (t.is_subagent) {
      const parent = collectedParentId(t);
      if (parent) {
        const id = byId.has(parent) || logSessionIds.has(parent)
          ? parent
          : aliasUuidForStem(parent, t);
        if (id && (byId.has(id) || logSessionIds.has(id))) {
          parentByChild.set(t.session_id, id);
          continue;
        }
      }
    }
    const parsedEnd = Date.parse(t.end_time ?? '');
    const endMs = Number.isFinite(parsedEnd) ? parsedEnd : null;
    const lastMs = endMs ?? (t.collected_at_ns > 0 ? Math.floor(t.collected_at_ns / 1_000_000) : null);
    // Codex rollout trajectories keep the full file stem (`rollout-<ts>-<uuid>`)
    // as session_id while the eBPF side reports the bare trailing UUID; fall
    // back to it when unambiguous so a session captured by both paths is merged.
    const uuid = aliasUuidForStem(t.session_id, t);
    const existing = byId.get(t.session_id) ?? (uuid ? byId.get(uuid) : undefined);
    if (existing) {
      if (existing.session_id !== t.session_id) mergedIds.set(t.session_id, existing.session_id);
      if (!existing.sources.includes('log')) {
        existing.sources.push('log');
      }
      existing.project = t.project || existing.project;
      existing.agent_name = existing.agent_name || t.agent_name;
      existing.model = existing.model || t.model_name;
      // The complete log remains the preferred source for the first prompt.
      existing.first_message = t.first_user_message ?? existing.first_message;
      // Collection time can be newer than the prompt it read. Compare actual
      // source activity, and keep the chosen preview's time across ID aliases.
      const previousPreviewMs = lastPreviewMsById.get(existing.session_id);
      const hasNewerPreview = previousPreviewMs != null && endMs !== null && previousPreviewMs > endMs;
      if (t.last_user_message != null && !hasNewerPreview) {
        existing.last_message = t.last_user_message;
        lastPreviewMsById.set(existing.session_id, t.last_user_message.trim() ? endMs : null);
      }
      // A Codex parent's children are tallied under the collected rollout
      // stem while this row may have been initialized from the bare eBPF
      // UUID (count 0). Carry the collected parent's count over, taking the
      // max so an exact-ID parent — already counted at initialization — is
      // not double-counted.
      existing.subagent_count = Math.max(
        existing.subagent_count,
        subagentCount.get(t.session_id) ?? 0,
      );
      if (lastMs !== null && (existing.last_active_ms === null || lastMs > existing.last_active_ms)) {
        existing.last_active_ms = lastMs;
      }
    } else {
      lastPreviewMsById.set(t.session_id, t.last_user_message?.trim() ? endMs : null);
      byId.set(t.session_id, {
        session_id: t.session_id,
        sources: ['log'],
        agent_name: t.agent_name || null,
        project: t.project || null,
        model: t.model_name,
        count: t.num_steps,
        input_tokens: t.total_prompt_tokens,
        output_tokens: t.total_completion_tokens,
        first_message: t.first_user_message ?? null,
        last_message: t.last_user_message ?? null,
        last_active_ms: lastMs,
        subagent_count: subagentCount.get(t.session_id) ?? 0,
      });
    }
  }

  // The viewer exposes only direct children. Walk from visible roots so a
  // folded parent cannot hide its child's only remaining capture. Leave
  // captures in malformed cycles alone since they have no known root.
  const children = new Map<string, string[]>();
  for (const [child, parent] of parentByChild) {
    const id = mergedIds.get(parent) ?? parent;
    const group = children.get(id) ?? [];
    group.push(child);
    children.set(id, group);
  }
  const queue = Array.from(children.keys()).filter((id) => !parentByChild.has(id));
  for (const parent of queue) {
    for (const child of children.get(parent) ?? []) {
      if (byId.has(parent)) byId.delete(child);
      queue.push(child);
    }
  }

  return Array.from(byId.values())
    .sort((a, b) => (b.last_active_ms ?? 0) - (a.last_active_ms ?? 0));
}
