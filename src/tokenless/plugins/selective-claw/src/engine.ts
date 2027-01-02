import type { DatabaseSync } from "node:sqlite";
import type {
  AgentMessage,
  AssembleResult,
  BootstrapResult,
  CompactResult,
  ContextEngine,
  ContextEngineInfo,
  IngestResult,
} from "./openclaw-bridge.js";
import type { SelectiveClawConfig } from "./types.js";
import { MAX_PARALLEL_SUMMARIES, SessionSummaryRequests, type SummarizeFn } from "./summarize.js";
import { runMigrations } from "./db/migration.js";
import { MessageStore } from "./store/message-store.js";
import type { MessageRecord, RecallAlias } from "./store/message-store.js";
import { Assembler } from "./assembler.js";
import { TokenBudgetExceededError } from "./budget-error.js";
import { estimateTokens } from "./estimate-tokens.js";
import { normalizeMessageRole } from "./openclaw-bridge.js";

const MAX_CACHED_SESSIONS = 10;
const DEFAULT_TOKEN_BUDGET = 128_000;

type ReconcileMessage = {
  role: string;
  content: string;
  toolIdentity: string | null;
  timestampIsIdentity: boolean;
  userTimestamp: number | null;
};

// Require an explicit timezone; fractional precision beyond milliseconds is truncated by Date.parse.
const ISO_TIMESTAMP = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/;

function userReplayTime(message: AgentMessage): {
  timestampIsIdentity: boolean;
  userTimestamp: number | null;
} {
  // A host-generated synthetic user message may be regenerated with a new timestamp.
  const timestampIsIdentity = message.role === "user" && message.synthetic !== true;
  const raw: unknown = message.timestamp;
  const timestamp = typeof raw === "string" && ISO_TIMESTAMP.test(raw)
    ? Date.parse(raw)
    : raw;
  return {
    timestampIsIdentity,
    userTimestamp: timestampIsIdentity &&
      typeof timestamp === "number" && Number.isSafeInteger(timestamp)
      ? timestamp
      : null,
  };
}

function toolIdentity(message: AgentMessage): string | null {
  if (!["tool", "toolResult", "tool_result"].includes(message.role)) return null;
  // Compare stable tool semantics; replay timestamps do not identify a result.
  return JSON.stringify([
    message.toolCallId ?? null,
    message.toolUseId ?? null,
    message.toolName ?? null,
    message.isError ?? null,
  ]);
}

function messagesMatch(left: ReconcileMessage, right: ReconcileMessage): boolean {
  return left.role === right.role &&
    left.content === right.content &&
    left.toolIdentity === right.toolIdentity;
}

function suffixOverlap(
  stored: ReconcileMessage[],
  incoming: ReconcileMessage[],
): number {
  if (stored.length === 0 || incoming.length === 0) return 0;

  // Prefix fallback keeps matching linear even for repeated message patterns.
  const fallback = new Array<number>(incoming.length).fill(0);
  let matched = 0;
  for (let i = 1; i < incoming.length; i++) {
    while (matched > 0 && !messagesMatch(incoming[i], incoming[matched])) {
      matched = fallback[matched - 1];
    }
    if (messagesMatch(incoming[i], incoming[matched])) matched++;
    fallback[i] = matched;
  }

  matched = 0;
  for (const message of stored) {
    while (matched > 0 && (matched === incoming.length || !messagesMatch(message, incoming[matched]))) {
      matched = fallback[matched - 1];
    }
    if (messagesMatch(message, incoming[matched])) matched++;
  }
  return matched;
}

export class SelectiveContextEngine implements ContextEngine {
  readonly info: ContextEngineInfo = {
    id: "selective-claw",
    name: "Selective Context Injection",
    version: "0.5.0",
    ownsCompaction: true,
  };

  private activeSessionId: string | null = null;
  private turnSummaryCache = new Map<string, Map<number, string>>();
  private summaryRequests = new Map<string, SessionSummaryRequests>();
  private turnMessagesCache = new Map<string, Map<number, AgentMessage[]>>();
  private sessionAccessOrder: string[] = [];

  private store: MessageStore;
  private assembler: Assembler;
  private migrated = false;
  private config: SelectiveClawConfig;
  private summarizeFn: SummarizeFn | null = null;

  constructor(
    private db: DatabaseSync,
    config: SelectiveClawConfig,
  ) {
    this.config = config;
    this.ensureMigrated();
    this.store = new MessageStore(db);
    this.assembler = new Assembler(config.freshTailTurns);
  }

  private ensureMigrated(): void {
    if (this.migrated) return;
    runMigrations(this.db);
    this.migrated = true;
  }

  setSummarizeFn(fn: SummarizeFn): void {
    this.summarizeFn = fn;
  }

  getStore(): MessageStore {
    return this.store;
  }

  getActiveSessionId(): string | null {
    return this.activeSessionId;
  }

  async bootstrap(params: {
    sessionId: string;
    sessionKey?: string;
    messages?: AgentMessage[];
  }): Promise<BootstrapResult> {
    this.activeSessionId = params.sessionId;
    this.touchSession(params.sessionId);

    if (params.messages && params.messages.length > 0) {
      const existingCount = this.store.getMessageCount(params.sessionId);
      if (existingCount === 0) {
        this.importMessages(params.sessionId, params.messages);
        return { bootstrapped: true, importedMessages: params.messages.length };
      }
    }

    return { bootstrapped: true, importedMessages: 0 };
  }

  async ingest(params: {
    sessionId: string;
    sessionKey?: string;
    message: AgentMessage;
  }): Promise<IngestResult> {
    this.activeSessionId = params.sessionId;
    this.touchSession(params.sessionId);

    const { message, sessionId } = params;
    const role = normalizeMessageRole(message.role);
    const content = this.extractContent(message);
    const seq = this.store.getNextSeq(sessionId);

    let turnSeq: number;
    if (role === "user" || role === "system") {
      turnSeq = this.store.getMaxTurnSeq(sessionId) + 1;
    } else {
      turnSeq = Math.max(this.store.getMaxTurnSeq(sessionId), 1);
    }

    this.store.createMessage({
      sessionId,
      seq,
      turnSeq,
      role,
      content,
      tokenCount: estimateTokens(content),
      rawMessage: JSON.stringify(message),
    });

    return { ingested: true };
  }

  async assemble(params: {
    sessionId: string;
    sessionKey?: string;
    messages: AgentMessage[];
    tokenBudget?: number;
    prompt?: string;
  }): Promise<AssembleResult> {
    this.activeSessionId = params.sessionId;
    this.touchSession(params.sessionId);

    let records: MessageRecord[];
    if (params.messages && params.messages.length > 0) {
      records = this.reconcileMessages(params.sessionId, params.messages);
    } else {
      records = this.store.getMessages(params.sessionId);
    }

    let messages: AgentMessage[];
    if (params.messages && params.messages.length > 0) {
      messages = params.messages;
    } else {
      const stored = records;
      if (stored.length === 0) {
        return { messages: [], estimatedTokens: 0 };
      }
      messages = stored.map((message) => this.restoreMessage(message));
    }

    const tokenBudget =
      typeof params.tokenBudget === "number" &&
      Number.isFinite(params.tokenBudget) &&
      params.tokenBudget > 0
        ? params.tokenBudget
        : DEFAULT_TOKEN_BUDGET;

    const turns = this.deriveTurns(messages);
    const recallAliases = new Map<number, RecallAlias>();
    let result: ReturnType<Assembler["assemble"]>;
    try {
      const finish = this.assembler.prepare({
        messages,
        tokenBudget,
        freshTailTurns: this.config.freshTailTurns,
      });
      const bindings = this.bindSummaryTurns(
        turns, records, this.store.getMessages(params.sessionId), recallAliases,
      );
      const summaries = await this.generateMissingSummaries(params.sessionId, turns, bindings);
      result = finish(summaries);
    } catch (error) {
      if (error instanceof TokenBudgetExceededError) {
        console.warn(
          `[selective-claw] context assembly refused: ${error.message}`,
        );
      }
      throw error;
    }
    if (result.stats.omittedTurns > 0) {
      console.warn(
        `[selective-claw] omitted turns 1-${result.stats.omittedTurns} to fit token budget ${tokenBudget}; original messages remain archived`,
      );
    }

    this.saveRecallWindow(params.sessionId, turns, recallAliases);

    return {
      messages: result.messages,
      estimatedTokens: result.estimatedTokens,
    };
  }

  async afterTurn(params: {
    sessionId: string;
    sessionKey?: string;
    messages?: AgentMessage[];
  }): Promise<void> {
    this.activeSessionId = params.sessionId;
    this.touchSession(params.sessionId);

    if (params.messages && params.messages.length > 0) {
      this.reconcileMessages(params.sessionId, params.messages);
    }

    const stored = this.store.getMessages(params.sessionId);
    if (stored.length === 0) return;

    const messages = stored.map((message) => this.restoreMessage(message));
    const turns = this.deriveTurns(messages);
    if (turns.length > this.config.freshTailTurns && this.summarizeFn) {
      const bindings = this.bindSummaryTurns(turns, stored, stored);
      await this.generateMissingSummaries(params.sessionId, turns, bindings);
    }
  }

  async compact(params: {
    sessionId: string;
    sessionKey?: string;
    tokenBudget?: number;
    force?: boolean;
  }): Promise<CompactResult> {
    return {
      ok: true,
      compacted: true,
      reason: "context managed by assemble",
    };
  }

  expandTurns(sessionId: string, turnSeqs: number[]): {
    found: number;
    turns: Array<{ turnSeq: number; messages: Array<{ role: string; content: string }> }>;
  } {
    const requestedTurns = [...new Set(turnSeqs)];
    const cache = this.turnMessagesCache.get(sessionId);
    const turnMap = new Map<number, Array<{ role: string; content: string }>>();
    for (const seq of requestedTurns) {
      const messages = cache?.get(seq);
      if (messages) {
        turnMap.set(seq, messages.map((message) => ({
          role: message.role,
          content: this.extractContent(message),
        })));
      }
    }

    const missingTurns = requestedTurns.filter((seq) => !turnMap.has(seq));
    if (missingTurns.length > 0) {
      const aliases = this.store.getRecallAliases(sessionId, missingTurns);
      // Missing aliases are direct archive requests. A null alias is an
      // unavailable live label and must never fall through to the archive ID.
      const archiveIds = new Set<number>();
      for (const seq of missingTurns) {
        const alias = aliases.get(seq);
        if (alias !== null) archiveIds.add(alias?.archiveTurn ?? seq);
      }
      const archived = new Map<number, MessageRecord[]>();
      for (const message of this.store.getMessagesByTurnSeqs(sessionId, [...archiveIds])) {
        const group = archived.get(message.turnSeq) ?? [];
        group.push(message);
        archived.set(message.turnSeq, group);
      }
      for (const seq of missingTurns) {
        const alias = aliases.get(seq);
        if (alias === null) continue;
        const rows = archived.get(alias?.archiveTurn ?? seq);
        if (!rows) continue;
        if (alias === undefined) {
          turnMap.set(seq, rows.map(({ role, content }) => ({ role, content })));
          continue;
        }
        const bounded = rows.filter(({ seq }) => seq <= alias.endSeq);
        if (bounded.length !== alias.messageCount || bounded.at(-1)?.seq !== alias.endSeq) continue;
        turnMap.set(seq, bounded.map((row) => {
          const message = this.restoreMessage(row);
          return { role: message.role, content: this.extractContent(message) };
        }));
      }
    }

    const result = requestedTurns
      .filter((ts) => turnMap.has(ts))
      .map((ts) => ({ turnSeq: ts, messages: turnMap.get(ts)! }));

    return { found: result.length, turns: result };
  }

  private reconcileMessages(sessionId: string, messages: AgentMessage[]): MessageRecord[] {
    const records = this.store.getMessages(sessionId);
    const stored = records.map((message) => {
      const original = this.restoreMessage(message);
      return {
        role: message.role,
        content: message.content,
        toolIdentity: toolIdentity(original),
        ...userReplayTime(original),
      };
    });
    const incoming = messages.map((message) => ({
      role: normalizeMessageRole(message.role),
      content: this.extractContent(message),
      toolIdentity: toolIdentity(message),
      ...userReplayTime(message),
    }));
    // Keep legacy content reconciliation when either window lacks reliable
    // user timestamps. The linear overlap scan always compares content, not time.
    const canCompareTime = (message: ReconcileMessage) =>
      !message.timestampIsIdentity || message.userTimestamp !== null;
    const compareWindowTimes = stored.every(canCompareTime) && incoming.every(canCompareTime);

    // Preserve content-matched history even when the gateway re-stamps it and
    // appends new work. A complete replay or a completed matched turn is not
    // made new by a timestamp change.
    let matchLen = 0;
    const minLen = Math.min(stored.length, incoming.length);
    while (matchLen < minLen && messagesMatch(stored[matchLen], incoming[matchLen])) {
      matchLen++;
    }
    let overlap = suffixOverlap(stored.slice(matchLen), incoming.slice(matchLen));
    // Revisit the user at the start of a partially matched turn, not just
    // when divergence occurs immediately after the user. A later repeated
    // turn can share several assistant/tool messages before diverging.
    // Preserve earlier complete turns and an unfinished archived turn that
    // is simply extended. Timestamps alone cannot distinguish rewritten,
    // re-stamped responses from genuinely repeated turns in every case.
    if (compareWindowTimes && matchLen > 0 &&
      matchLen < incoming.length && matchLen < stored.length &&
      incoming[matchLen].role !== "user" && incoming[matchLen].role !== "system" &&
      records[matchLen].turnSeq === records[matchLen - 1].turnSeq) {
      let turnStart = matchLen - 1;
      while (turnStart > 0 &&
        records[turnStart - 1].turnSeq === records[matchLen].turnSeq) {
        turnStart--;
      }
      if (incoming[turnStart].role === "user" &&
        incoming[turnStart].timestampIsIdentity &&
        stored[turnStart].timestampIsIdentity &&
        stored[turnStart].userTimestamp !== incoming[turnStart].userTimestamp) {
        // Recompute from the user boundary to avoid attaching the unmatched
        // tail to another turn. A coherent archived suffix is still reused.
        matchLen = turnStart;
        overlap = suffixOverlap(stored.slice(matchLen), incoming.slice(matchLen));
      }
    }
    const toImport = messages.slice(matchLen + overlap);
    this.importMessages(sessionId, toImport);
    const imported = this.store.getMessages(sessionId).slice(stored.length);
    return [
      ...records.slice(0, matchLen),
      ...records.slice(records.length - overlap),
      ...imported,
    ];
  }

  private importMessages(sessionId: string, messages: AgentMessage[]): void {
    if (messages.length === 0) return;

    // A partial bootstrap looks complete to retries; keep the batch indivisible.
    this.db.exec("SAVEPOINT selective_claw_import");
    try {
      let seq = this.store.getNextSeq(sessionId);
      let turnSeq = this.store.getMaxTurnSeq(sessionId);

      for (const msg of messages) {
        const role = normalizeMessageRole(msg.role);
        const content = this.extractContent(msg);

        if (role === "user" || role === "system") {
          turnSeq++;
        } else if (turnSeq === 0) {
          turnSeq = 1;
        }

        this.store.createMessage({
          sessionId,
          seq,
          turnSeq,
          role,
          content,
          tokenCount: estimateTokens(content),
          rawMessage: JSON.stringify(msg),
        });
        seq++;
      }
      this.db.exec("RELEASE selective_claw_import");
    } catch (error) {
      try {
        this.db.exec("ROLLBACK TO selective_claw_import");
        this.db.exec("RELEASE selective_claw_import");
      } catch (cleanupError) {
        // SQLite may already have aborted the transaction. Keep its original error;
        // releasing after a failed rollback could commit a partially written batch.
        console.warn("[selective-claw] message import failed; savepoint cleanup also failed", cleanupError);
      }
      throw error;
    }
  }

  private bindSummaryTurns(
    turns: Array<{ turnSeq: number; messages: AgentMessage[] }>,
    records: MessageRecord[],
    archiveRecords: MessageRecord[],
    recallAliases?: Map<number, RecallAlias>,
  ): Map<number, number> {
    const archived = new Map<number, MessageRecord[]>();
    for (const record of archiveRecords) {
      const group = archived.get(record.turnSeq) ?? [];
      group.push(record);
      archived.set(record.turnSeq, group);
    }

    const bindings = new Map<number, number>();
    let offset = 0;
    for (const turn of turns) {
      const group = records.slice(offset, offset + turn.messages.length);
      offset += turn.messages.length;
      const archiveTurn = group[0]?.turnSeq;
      if (archiveTurn === undefined) continue;
      const complete = archived.get(archiveTurn);
      // Partial or rewritten turns keep a live summary without replacing an archive anchor.
      if (
        complete && group.length === complete.length &&
        group.every((record, index) => record.seq === complete[index].seq)
      ) {
        bindings.set(turn.turnSeq, archiveTurn);
        // The summary can reuse normalized archive identity. A cold recall
        // must also reproduce the exact tool response seen by the live window.
        if (recallAliases && group.every((record, index) => {
          const restored = this.restoreMessage(record);
          const live = turn.messages[index];
          return restored.role === live.role &&
            this.extractContent(restored) === this.extractContent(live);
        })) {
          recallAliases.set(turn.turnSeq, {
            archiveTurn,
            endSeq: group[group.length - 1].seq,
            messageCount: group.length,
          });
        }
      }
    }
    return bindings;
  }

  private async generateMissingSummaries(
    sessionId: string,
    turns: Array<{ turnSeq: number; messages: AgentMessage[] }>,
    bindings: Map<number, number>,
  ): Promise<Map<number, string>> {
    const archived = this.getSummariesForSession(sessionId);
    const summaries = new Map<number, string>();
    for (const [liveTurn, archiveTurn] of bindings) {
      const summary = archived.get(archiveTurn);
      if (summary !== undefined) summaries.set(liveTurn, summary);
    }

    const olderTurns = turns.slice(0, -this.config.freshTailTurns);
    const summarizeFn = this.summarizeFn;
    if (!summarizeFn || olderTurns.length === 0) return summaries;
    const needSummary = olderTurns.filter((turn) => !summaries.has(turn.turnSeq));
    if (needSummary.length === 0) return summaries;
    const requests = this.summaryRequests.get(sessionId) ?? new SessionSummaryRequests();
    this.summaryRequests.set(sessionId, requests);

    for (let offset = 0; offset < needSummary.length; offset += MAX_PARALLEL_SUMMARIES) {
      if (this.summaryRequests.get(sessionId) !== requests) break;
      const batch = needSummary.slice(offset, offset + MAX_PARALLEL_SUMMARIES);
      await Promise.all(batch.map(async (turn) => {
        const archiveTurn = bindings.get(turn.turnSeq);
        const ready = archiveTurn === undefined ? undefined : archived.get(archiveTurn);
        if (ready !== undefined) {
          summaries.set(turn.turnSeq, ready);
          return;
        }
        const text = turn.messages
          .map((message) => `${message.role}: ${this.extractContent(message)}`)
          .join("\n");
        const summary = await requests.request(text, summarizeFn);
        summaries.set(turn.turnSeq, typeof summary === "string" ? summary : summary.preview);
        if (typeof summary !== "string" || archiveTurn === undefined || archived.has(archiveTurn)) return;
        if (this.summaryRequests.get(sessionId) !== requests) return;
        archived.set(archiveTurn, summary);
        try {
          this.store.setTurnSummary(sessionId, archiveTurn, summary);
        } catch {
          // best-effort persist
        }
      }));
    }
    return summaries;
  }

  private saveRecallWindow(
    sessionId: string,
    turns: Array<{ turnSeq: number; messages: AgentMessage[] }>,
    aliases: ReadonlyMap<number, RecallAlias>,
  ): void {
    // Failure must abort assembly before publishing new labels or cache entries:
    // continuing with the previous durable window would return unrelated turns.
    this.store.replaceRecallAliases(sessionId, new Map(
      turns.map((turn) => [turn.turnSeq, aliases.get(turn.turnSeq) ?? null]),
    ));
    // Summary generation awaited: re-track a session evicted before this publication.
    this.touchSession(sessionId);
    this.turnMessagesCache.set(sessionId, new Map(
      turns.map((turn) => [turn.turnSeq, turn.messages]),
    ));
  }

  private touchSession(sessionId: string): void {
    const idx = this.sessionAccessOrder.indexOf(sessionId);
    if (idx !== -1) this.sessionAccessOrder.splice(idx, 1);
    this.sessionAccessOrder.push(sessionId);

    while (this.sessionAccessOrder.length > MAX_CACHED_SESSIONS) {
      const evicted = this.sessionAccessOrder.shift()!;
      this.turnSummaryCache.delete(evicted);
      this.summaryRequests.delete(evicted);
      this.turnMessagesCache.delete(evicted);
    }
  }

  private deriveTurns(messages: AgentMessage[]): Array<{ turnSeq: number; messages: AgentMessage[] }> {
    const turns: Array<{ turnSeq: number; messages: AgentMessage[] }> = [];
    let turnSeq = 0;
    let current: { turnSeq: number; messages: AgentMessage[] } | null = null;

    for (const msg of messages) {
      const role = normalizeMessageRole(msg.role);
      if (role === "user" || role === "system") {
        turnSeq++;
        current = { turnSeq, messages: [] };
        turns.push(current);
      }
      if (!current) {
        turnSeq = 1;
        current = { turnSeq, messages: [] };
        turns.push(current);
      }
      current.messages.push(msg);
    }

    return turns;
  }

  private getSummariesForSession(sessionId: string): Map<number, string> {
    if (this.turnSummaryCache.has(sessionId)) {
      return this.turnSummaryCache.get(sessionId)!;
    }

    const map = new Map<number, string>();
    try {
      const stored = this.store.getTurnSummaries(sessionId);
      for (const s of stored) {
        map.set(s.turnSeq, s.summary);
      }
    } catch {
      // best-effort
    }
    this.turnSummaryCache.set(sessionId, map);
    return map;
  }

  private restoreMessage(message: MessageRecord): AgentMessage {
    if (message.rawMessage) {
      try {
        const raw = JSON.parse(message.rawMessage);
        if (raw && typeof raw === "object" && !Array.isArray(raw) && typeof raw.role === "string") {
          return raw as AgentMessage;
        }
      } catch {
        // Older archives may contain incomplete raw payloads.
      }
    }
    return { role: message.role, content: message.content };
  }

  private extractContent(message: AgentMessage): string {
    if (typeof message.content === "string") return message.content;
    if (Array.isArray(message.content)) {
      return message.content
        .map((block: any) => {
          if (typeof block === "string") return block;
          if (block?.type === "text" && typeof block.text === "string") return block.text;
          if (block?.type === "tool_result" && typeof block.output === "string") return block.output;
          return JSON.stringify(block);
        })
        .join("\n");
    }
    if (message.content != null) return JSON.stringify(message.content);
    return "";
  }
}
