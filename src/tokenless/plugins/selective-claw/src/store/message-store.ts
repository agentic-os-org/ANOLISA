import type { DatabaseSync, StatementSync } from "node:sqlite";
import { sanitizeFts5Query } from "../fts5-sanitize.js";

export type MessageRole = "system" | "user" | "assistant" | "tool";

export type CreateMessageInput = {
  sessionId: string;
  seq: number;
  turnSeq: number;
  role: MessageRole;
  content: string;
  tokenCount: number;
  rawMessage?: string;
};

export type MessageRecord = {
  messageId: number;
  sessionId: string;
  seq: number;
  turnSeq: number;
  role: MessageRole;
  content: string;
  tokenCount: number;
  rawMessage: string | null;
  createdAt: string;
};

type RawMessageRow = {
  message_id: number;
  session_id: string;
  seq: number;
  turn_seq: number;
  role: string;
  content: string;
  token_count: number;
  raw_message: string | null;
  created_at: string;
};

export type RecallAlias = {
  archiveTurn: number;
  endSeq: number;
  messageCount: number;
};

type RawRecallAliasRow = {
  live_turn_seq: number;
  archive_turn_seq: number | null;
  archive_end_seq: number | null;
  archive_count: number | null;
};

type RawCountRow = {
  count: number;
};

type RawMaxSeqRow = {
  max_seq: number | null;
};

function toMessageRecord(row: RawMessageRow): MessageRecord {
  return {
    messageId: row.message_id,
    sessionId: row.session_id,
    seq: row.seq,
    turnSeq: row.turn_seq,
    role: row.role as MessageRole,
    content: row.content,
    tokenCount: row.token_count,
    rawMessage: row.raw_message,
    createdAt: row.created_at,
  };
}

export class MessageStore {
  private statements = new Map<string, StatementSync>();

  constructor(private db: DatabaseSync) {}

  private prepare(sql: string): StatementSync {
    let statement = this.statements.get(sql);
    if (!statement) {
      statement = this.db.prepare(sql);
      this.statements.set(sql, statement);
    }
    return statement;
  }

  createMessage(input: CreateMessageInput): MessageRecord {
    const row = this.prepare(`
      INSERT INTO messages (session_id, seq, turn_seq, role, content, token_count, raw_message)
      VALUES (?, ?, ?, ?, ?, ?, ?)
      RETURNING message_id, session_id, seq, turn_seq, role, content, token_count, raw_message, created_at
    `).get(
      input.sessionId,
      input.seq,
      input.turnSeq,
      input.role,
      input.content,
      input.tokenCount,
      input.rawMessage ?? null,
    ) as RawMessageRow;

    return toMessageRecord(row);
  }

  getMessages(sessionId: string): MessageRecord[] {
    const rows = this.prepare(
      `SELECT message_id, session_id, seq, turn_seq, role, content, token_count, raw_message, created_at
       FROM messages WHERE session_id = ? ORDER BY seq ASC`
    ).all(sessionId) as RawMessageRow[];

    return rows.map(toMessageRecord);
  }

  getMessageCount(sessionId: string): number {
    const row = this.prepare(
      `SELECT COUNT(*) as count FROM messages WHERE session_id = ?`
    ).get(sessionId) as RawCountRow;
    return row.count;
  }

  getNextSeq(sessionId: string): number {
    const row = this.prepare(
      `SELECT MAX(seq) as max_seq FROM messages WHERE session_id = ?`
    ).get(sessionId) as RawMaxSeqRow;
    return (row.max_seq ?? 0) + 1;
  }

  getLastUserSeq(sessionId: string): number | null {
    const row = this.prepare(
      `SELECT MAX(seq) as max_seq FROM messages WHERE session_id = ? AND role = 'user'`
    ).get(sessionId) as RawMaxSeqRow;
    return row.max_seq ?? null;
  }

  getMaxTurnSeq(sessionId: string): number {
    const row = this.prepare(
      `SELECT MAX(turn_seq) as max_seq FROM messages WHERE session_id = ?`
    ).get(sessionId) as RawMaxSeqRow;
    return row.max_seq ?? 0;
  }

  getLastMessage(sessionId: string): MessageRecord | null {
    const row = this.prepare(
      `SELECT message_id, session_id, seq, turn_seq, role, content, token_count, raw_message, created_at
       FROM messages WHERE session_id = ? ORDER BY seq DESC LIMIT 1`
    ).get(sessionId) as RawMessageRow | undefined;
    return row ? toMessageRecord(row) : null;
  }

  searchMessages(sessionId: string, query: string, limit: number): MessageRecord[] {
    try {
      return this.searchMessagesPage(sessionId, query, limit);
    } catch {
      return [];
    }
  }

  // Discovery tools must distinguish an unavailable index from a successful miss.
  searchMessagesPage(sessionId: string, query: string, limit: number, offset = 0): MessageRecord[] {
    const sanitized = sanitizeFts5Query(query);
    const rows = this.prepare(`
        SELECT m.message_id, m.session_id, m.seq, m.turn_seq, m.role, m.content, m.token_count, m.raw_message, m.created_at
        FROM messages_fts fts
        JOIN messages m ON m.message_id = fts.rowid
        WHERE messages_fts MATCH ? AND m.session_id = ?
        ORDER BY rank, m.message_id
        LIMIT ? OFFSET ?
      `).all(sanitized, sessionId, limit, offset) as RawMessageRow[];

    return rows.map(toMessageRecord);
  }

  getMessagesByTurnSeqs(sessionId: string, turnSeqs: number[]): MessageRecord[] {
    if (turnSeqs.length === 0) return [];
    // The number of placeholders is unbounded, so these statements stay uncached.
    const placeholders = turnSeqs.map(() => "?").join(",");
    const rows = this.db.prepare(`
      SELECT message_id, session_id, seq, turn_seq, role, content, token_count, raw_message, created_at
      FROM messages
      WHERE session_id = ? AND turn_seq IN (${placeholders})
      ORDER BY seq ASC
    `).all(sessionId, ...turnSeqs) as RawMessageRow[];

    return rows.map(toMessageRecord);
  }

  /** Replace one window atomically; null means its live turn has no complete archive anchor. */
  replaceRecallAliases(sessionId: string, aliases: ReadonlyMap<number, RecallAlias | null>): void {
    // Include old keys absent from the incoming window before taking a writer lock.
    const current = this.prepare(
      `SELECT live_turn_seq, archive_turn_seq, archive_end_seq, archive_count
       FROM recall_aliases WHERE session_id = ?`,
    ).all(sessionId) as RawRecallAliasRow[];
    if (
      current.length === aliases.size &&
      current.every((row) => {
        const alias = aliases.get(row.live_turn_seq);
        return alias !== undefined &&
          (alias?.archiveTurn ?? null) === row.archive_turn_seq &&
          (alias?.endSeq ?? null) === row.archive_end_seq &&
          (alias?.messageCount ?? null) === row.archive_count;
      })
    ) {
      return;
    }
    this.db.exec("SAVEPOINT recall_aliases");
    try {
      this.prepare("DELETE FROM recall_aliases WHERE session_id = ?").run(sessionId);
      const insert = this.prepare(`
        INSERT INTO recall_aliases (
          session_id, live_turn_seq, archive_turn_seq, archive_end_seq, archive_count
        ) VALUES (?, ?, ?, ?, ?)
      `);
      for (const [liveTurn, alias] of aliases) {
        insert.run(
          sessionId, liveTurn, alias?.archiveTurn ?? null, alias?.endSeq ?? null,
          alias?.messageCount ?? null,
        );
      }
      this.db.exec("RELEASE recall_aliases");
    } catch (error) {
      try {
        this.db.exec("ROLLBACK TO recall_aliases");
        this.db.exec("RELEASE recall_aliases");
      } catch (cleanupError) {
        // SQLite may have already rolled back the savepoint; preserve the write error.
        console.warn(
          "[selective-claw] recall alias update failed; savepoint cleanup also failed",
          cleanupError,
        );
      }
      throw error;
    }
  }

  getRecallAliases(sessionId: string, turnSeqs: number[]): Map<number, RecallAlias | null> {
    if (turnSeqs.length === 0) return new Map();
    const placeholders = turnSeqs.map(() => "?").join(",");
    const rows = this.db.prepare(`
      SELECT live_turn_seq, archive_turn_seq, archive_end_seq, archive_count FROM recall_aliases
      WHERE session_id = ? AND live_turn_seq IN (${placeholders})
    `).all(sessionId, ...turnSeqs) as RawRecallAliasRow[];
    return new Map(rows.map((row) => {
      const { archive_turn_seq: archiveTurn, archive_end_seq: endSeq, archive_count: messageCount } = row;
      const alias = archiveTurn === null || endSeq === null || messageCount === null
        ? null : { archiveTurn, endSeq, messageCount };
      return [row.live_turn_seq, alias];
    }));
  }

  setTurnSummary(sessionId: string, turnSeq: number, summary: string): void {
    this.prepare(`
      UPDATE messages SET summary = ?
      WHERE message_id = (
        SELECT message_id FROM messages
        WHERE session_id = ? AND turn_seq = ?
        ORDER BY seq ASC LIMIT 1
      )
    `).run(summary, sessionId, turnSeq);
  }

  getTurnSummaries(sessionId: string): { turnSeq: number; summary: string }[] {
    const rows = this.prepare(`
      SELECT DISTINCT turn_seq, summary FROM messages
      WHERE session_id = ? AND summary IS NOT NULL
      ORDER BY turn_seq ASC
    `).all(sessionId) as Array<{ turn_seq: number; summary: string }>;

    return rows.map((r) => ({ turnSeq: r.turn_seq, summary: r.summary }));
  }

  getDistinctTurnSeqs(sessionId: string): number[] {
    const rows = this.prepare(`
      SELECT DISTINCT turn_seq FROM messages
      WHERE session_id = ?
      ORDER BY turn_seq ASC
    `).all(sessionId) as Array<{ turn_seq: number }>;

    return rows.map((r) => r.turn_seq);
  }

}
