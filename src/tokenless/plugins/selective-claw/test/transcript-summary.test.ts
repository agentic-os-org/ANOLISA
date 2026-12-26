import { afterEach, beforeEach, expect, it } from "vitest";
import type { DatabaseSync } from "node:sqlite";
import { closeConnection, createConnection } from "../src/db/connection.js";
import { SelectiveContextEngine } from "../src/engine.js";

const config = { dbPath: ":memory:", enabled: true, freshTailTurns: 1 };
const sessionId = "resume";
let db: DatabaseSync;
let engine: SelectiveContextEngine;
beforeEach(() => { db = createConnection(":memory:"); engine = new SelectiveContextEngine(db, config); });
afterEach(() => closeConnection(db));

function checkpoint(role: string, summary: string) {
  return role === "branchSummary"
    ? { role, summary, fromId: "branch-leaf", timestamp: 10 }
    : { role, summary, tokensBefore: 9000, timestamp: 10 };
}

it.each(["branchSummary", "compactionSummary"])("archives changed %s text across replay", async (role) => {
  const old = checkpoint(role, "Release date was Tuesday");
  const revised = checkpoint(role, "Release date was Friday");
  await engine.assemble({ sessionId, messages: [old] });
  const displayed = await engine.assemble({ sessionId, messages: [revised] });
  expect(displayed.messages).toEqual([revised]);
  await engine.afterTurn({ sessionId, messages: [{ ...revised, timestamp: 20 }] });
  const archive = engine.getStore().getMessages(sessionId);
  expect(archive.map((row) => row.content)).toEqual([old.summary, revised.summary]);
  expect(JSON.parse(archive[1].rawMessage!)).toEqual(revised);
  const reopened = new SelectiveContextEngine(db, config);
  expect(reopened.expandTurns(sessionId, [2]).turns[0].messages[0].content).toBe(revised.summary);
});

it.each(["branchSummary", "compactionSummary"])("keeps %s turn numbers aligned with recall", async (role) => {
  const summary = checkpoint(role, "Use the green release");
  const messages = [
    { role: "user", content: "First request" },
    { role: "assistant", content: "First answer" },
    summary,
    { role: "user", content: "Continue" },
  ];
  const result = await engine.assemble({ sessionId, messages });
  expect(result.messages[0].content).toContain("Turn 2: [no summary] Use the green release");
  expect(result.messages.slice(1)).toEqual(messages.slice(-1));
  expect(engine.expandTurns(sessionId, [2]).turns[0].messages[0].content).toBe(summary.summary);
  engine.setSummarizeFn(async (text) => text);
  const generated = await engine.assemble({ sessionId, messages });
  expect(generated.messages[0].content).toContain(`Turn 2: ${role}: ${summary.summary}`);
});

it("repairs previously archived checkpoint projections without duplicating replayed history", async () => {
  const summary = checkpoint("compactionSummary", "Keep the blue milestone");
  const question = { role: "user", content: "Continue" };
  const store = engine.getStore();
  store.createMessage({
    sessionId, seq: 1, turnSeq: 1, role: "user", content: "", tokenCount: 0,
    rawMessage: JSON.stringify(summary),
  });
  store.setTurnSummary(sessionId, 1, "Old summary of empty input");
  store.createMessage({
    sessionId, seq: 2, turnSeq: 2, role: "user", content: question.content,
    tokenCount: 2, rawMessage: JSON.stringify(question),
  });
  store.setTurnSummary(sessionId, 2, "Existing good summary");
  db.exec("PRAGMA user_version = 0");

  const reopened = new SelectiveContextEngine(db, config);
  const target = reopened.getStore();
  expect(target.searchMessages(sessionId, "milestone", 10).map((row) => row.seq)).toEqual([1]);
  expect(target.getTurnSummaries(sessionId)).toEqual([{ turnSeq: 2, summary: "Existing good summary" }]);
  expect(reopened.expandTurns(sessionId, [1]).turns[0].messages).toEqual([
    { role: summary.role, content: summary.summary },
  ]);
  await reopened.assemble({ sessionId, messages: [summary, question] });
  expect(target.getMessageCount(sessionId)).toBe(2);
});

it("distinguishes user, branch and compaction messages carrying the same visible text", async () => {
  const text = "Keep this decision";
  for (const message of [
    { role: "user", content: text }, checkpoint("branchSummary", text), checkpoint("compactionSummary", text),
  ]) {
    await engine.assemble({ sessionId, messages: [message] });
    await engine.afterTurn({ sessionId, messages: [message] });
  }
  const roles = engine.getStore().getMessages(sessionId).map((row) => JSON.parse(row.rawMessage!).role);
  expect(roles).toEqual(["user", "branchSummary", "compactionSummary"]);
});
