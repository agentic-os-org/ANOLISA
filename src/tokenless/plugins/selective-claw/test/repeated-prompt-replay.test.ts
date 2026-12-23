import { afterEach, beforeEach, expect, it } from "vitest";
import type { DatabaseSync } from "node:sqlite";
import { mkdtempSync, rmSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { createConnection, closeConnection } from "../src/db/connection.js";
import { SelectiveContextEngine } from "../src/engine.js";
import type { AgentMessage } from "../src/openclaw-bridge.js";

const config = { freshTailTurns: 1, dbPath: ":memory:", enabled: true };
const firstTime = Date.UTC(2026, 11, 16, 1);
const nextTime = firstTime + 100_000;
const prompt = "What is the release status?";
const initial: AgentMessage[] = [
  { role: "user", content: prompt, timestamp: firstTime },
  { role: "assistant", content: "Waiting for review.", timestamp: firstTime + 1 },
  { role: "user", content: "Run the regressions.", timestamp: firstTime + 2 },
  { role: "assistant", content: "Tests passed.", timestamp: firstTime + 3 },
];
const recent: AgentMessage[] = [
  { role: "user", content: prompt, timestamp: nextTime },
  { role: "assistant", content: "Ready.", timestamp: nextTime + 1 },
];

let db: DatabaseSync;
let engine: SelectiveContextEngine;
beforeEach(() => { db = createConnection(":memory:"); engine = new SelectiveContextEngine(db, config); });
afterEach(() => closeConnection(db));

it("preserves the second occurrence of an identical user prompt with a new timestamp", async () => {
  await engine.bootstrap({ sessionId: "s", messages: initial });
  await engine.afterTurn({ sessionId: "s", messages: recent });
  const reader = new SelectiveContextEngine(db, config);
  const rows = reader.getStore().getMessages("s");
  expect(rows.map(({role, turnSeq}) => [role, turnSeq])).toEqual([
    ["user", 1], ["assistant", 1], ["user", 2], ["assistant", 2],
    ["user", 3], ["assistant", 3],
  ]);
  expect(rows[4].rawMessage).toBe(JSON.stringify(recent[0]));
  expect(reader.expandTurns("s", [3]).turns[0].messages).toEqual([
    { role: "user", content: prompt },
    { role: "assistant", content: "Ready." },
  ]);
  for (const messages of [recent, [...initial, ...recent]]) {
    await reader.afterTurn({ sessionId: "s", messages });
    expect(reader.getStore().getMessageCount("s")).toBe(6);
  }
});

it("does not duplicate the same turn when a legacy snapshot drops user timestamps", async () => {
  await engine.bootstrap({ sessionId: "s", messages: initial });
  const legacy = initial.map(({timestamp: _timestamp, ...message}) => message);
  await engine.afterTurn({ sessionId: "s", messages: legacy });
  expect(engine.getStore().getMessageCount("s")).toBe(4);
});

it("treats equivalent legacy ISO and native epoch timestamps as the same replay", async () => {
  const older = [{
    ...initial[0], timestamp: "2026-12-16T09:00:00+08:00",
  } as unknown as AgentMessage, initial[1]];
  await engine.bootstrap({ sessionId: "s", messages: older });
  await engine.afterTurn({ sessionId: "s", messages: initial.slice(0, 2) });
  expect(engine.getStore().getMessageCount("s")).toBe(2);
});

it("does not re-import an identical tool turn after every timestamp shifts", async () => {
  const turn: AgentMessage[] = [
    initial[0],
    { role: "assistant", content: "Checking.", toolCallId: "c1", timestamp: firstTime + 1 },
    { role: "toolResult", content: "Ready", toolCallId: "c1", timestamp: firstTime + 2 },
    { ...initial[1], timestamp: firstTime + 3 },
  ];
  await engine.bootstrap({ sessionId: "s", messages: turn });
  const before = engine.getStore().getMessages("s");
  const shifted = turn.map(message => ({ ...message, timestamp: message.timestamp! + 500_000 }));
  await engine.afterTurn({ sessionId: "s", messages: shifted });
  expect(engine.getStore().getMessages("s").map(row => row.turnSeq)).toEqual([1, 1, 1, 1]);
  expect(engine.getStore().getMessages("s")).toEqual(before);
});
it("does not re-import an identical window with user timestamps in seconds", async () => {
  const window: AgentMessage[] = [...initial, { role: "assistant", content: "Done." }];
  await engine.bootstrap({ sessionId: "s", messages: window });
  const before = engine.getStore().getMessages("s");
  const seconds = window.map(message => message.role === "user"
    ? { ...message, timestamp: Math.floor(message.timestamp! / 1000) }
    : message);
  await engine.afterTurn({ sessionId: "s", messages: seconds });
  expect(engine.getStore().getMessages("s").map(row => row.turnSeq)).toEqual([1, 1, 2, 2, 2]);
  expect(engine.getStore().getMessages("s")).toEqual(before);
});
it("keeps the two occurrences and deduplicates replay after archive reopen", async () => {
  const directory = mkdtempSync(join(tmpdir(), "selective-prompt-replay-"));
  const fileConfig = { ...config, dbPath: join(directory, "archive.db") };
  const first = createConnection(fileConfig.dbPath);
  try {
    const writer = new SelectiveContextEngine(first, fileConfig);
    await writer.bootstrap({ sessionId: "s", messages: initial });
    await writer.afterTurn({ sessionId: "s", messages: recent });
  } finally {
    closeConnection(first);
  }
  const second = createConnection(fileConfig.dbPath);
  try {
    const reader = new SelectiveContextEngine(second, fileConfig);
    await reader.afterTurn({ sessionId: "s", messages: recent });
    expect(reader.getStore().getMessageCount("s")).toBe(6);
    expect(reader.expandTurns("s", [3]).turns[0].messages[1].content).toBe("Ready.");
  } finally {
    closeConnection(second);
    rmSync(directory, { recursive: true, force: true });
  }
});

it("does not collapse different prompt text on a timestamp tie", async () => {
  await engine.bootstrap({ sessionId: "s", messages: initial });
  await engine.afterTurn({
    sessionId: "s",
    messages: [{ ...initial[0], content: "Who is reviewing the release?" }],
  });
  const archived = engine.getStore().getMessages("s");
  expect(archived).toHaveLength(5);
  expect(archived[4].content).toBe("Who is reviewing the release?");
});


it.each(["prefix", "suffix"] as const)("does not re-import a re-stamped %s with a new turn", async (windowKind) => {
  const archived = windowKind === "prefix" ? initial.slice(0, 2) : initial;
  await engine.bootstrap({ sessionId: "s", messages: archived });
  const before = engine.getStore().getMessages("s");
  const window = windowKind === "prefix" ? archived : archived.slice(2);
  const replay = window.map(message => ({ ...message, timestamp: message.timestamp! + 500_000 }));
  const newTurn: AgentMessage[] = [
    { role: "user", content: "Run the next checks.", timestamp: firstTime + 600_000 },
    { role: "assistant", content: "Checks passed.", timestamp: firstTime + 600_001 },
  ];
  const delivery = [...replay, ...newTurn];
  await engine.afterTurn({ sessionId: "s", messages: delivery });
  const rows = engine.getStore().getMessages("s");
  expect(rows.slice(0, before.length)).toEqual(before);
  expect(rows.map(row => row.turnSeq)).toEqual(windowKind === "prefix"
    ? [1, 1, 2, 2] : [1, 1, 2, 2, 3, 3]);
  expect(rows.slice(-2).map(row => JSON.parse(row.rawMessage!))).toEqual(newTurn);
  await engine.afterTurn({ sessionId: "s", messages: delivery });
  expect(engine.getStore().getMessages("s")).toEqual(rows);
});

it("retains a repeated prompt at the boundary after a complete re-stamped turn", async () => {
  await engine.bootstrap({ sessionId: "s", messages: initial });
  const first = initial.slice(0, 2).map(message => ({ ...message, timestamp: message.timestamp! + 500_000 }));
  const repeat: AgentMessage[] = [
    { ...initial[2], timestamp: firstTime + 600_000 },
    { role: "assistant", content: "New checks passed.", timestamp: firstTime + 600_001 },
  ];
  const delivery = [...first, ...repeat];
  await engine.afterTurn({ sessionId: "s", messages: delivery });
  const rows = engine.getStore().getMessages("s");
  expect(rows.map(row => row.turnSeq)).toEqual([1, 1, 2, 2, 3, 3]);
  expect(rows.slice(-2).map(row => JSON.parse(row.rawMessage!))).toEqual(repeat);
  await engine.afterTurn({ sessionId: "s", messages: delivery });
  expect(engine.getStore().getMessages("s")).toEqual(rows);
});

it("continues an unfinished re-stamped prompt without duplicating it", async () => {
  await engine.bootstrap({ sessionId: "s", messages: [initial[0]] });
  const answer: AgentMessage = { role: "assistant", content: "Ready.", timestamp: nextTime + 1 };
  await engine.afterTurn({ sessionId: "s", messages: [{ ...initial[0], timestamp: nextTime }, answer] });
  const rows = engine.getStore().getMessages("s");
  expect(rows.map(row => row.turnSeq)).toEqual([1, 1]);
  expect(rows.map(row => row.content)).toEqual([prompt, "Ready."]);
});
