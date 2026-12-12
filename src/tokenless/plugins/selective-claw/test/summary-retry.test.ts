import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { mkdtempSync, rmSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { setImmediate } from "node:timers/promises";
import { closeConnection, createConnection } from "../src/db/connection.js";
import { SelectiveContextEngine } from "../src/engine.js";
import { createSummarizer } from "../src/summarize.js";

const start = Date.UTC(2026, 0, 1);
const retryInterval = 60_000;

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(start);
});
afterEach(() => {
  vi.useRealTimers();
});

it.each([
  ["error", false], ["error", true], ["empty", false], ["empty", true],
] as const)("retries after a model %s (reopen=%s)", async (failure, reopen) => {
  const directory = mkdtempSync(join(tmpdir(), "selective-summary-retry-"));
  const config = { dbPath: join(directory, "archive.db"), enabled: true, freshTailTurns: 1 };
  const sessionId = "release";
  const messages = [
    { role: "user", content: "Which branch will ship?" },
    { role: "assistant", content: "Ship the stable branch." },
    { role: "user", content: "Record the date." },
    { role: "assistant", content: "Wednesday." },
    { role: "user", content: "Continue." },
  ];
  let db = createConnection(config.dbPath);
  try {
    let engine = new SelectiveContextEngine(db, config);
    engine.setSummarizeFn(createSummarizer(async ({ messages: prompt }) => {
      if (prompt[0].content.includes("branch")) {
        if (failure === "empty") return { text: "<think>pending</think>" };
        throw new Error("temporarily unavailable");
      }
      // A valid model summary can match its preview verbatim.
      return { text: "Record the date." };
    }));
    const degraded = await engine.assemble({ sessionId, messages });
    expect(degraded.messages[0].content).toContain("Which branch will ship?");
    expect(degraded.messages.at(-1)).toEqual(messages.at(-1));
    expect(engine.getStore().getTurnSummaries(sessionId)).toEqual([
      { turnSeq: 2, summary: "Record the date." },
    ]);

    if (reopen) {
      closeConnection(db);
      db = createConnection(config.dbPath);
      engine = new SelectiveContextEngine(db, config);
    } else {
      vi.setSystemTime(start + retryInterval);
    }
    const recovered = vi.fn(async () => ({ text: "Ship the stable branch." }));
    engine.setSummarizeFn(createSummarizer(recovered));
    await engine.afterTurn({ sessionId });
    const result = await engine.assemble({ sessionId, messages: [] });
    expect(result.messages[0].content).toContain("Turn 1: Ship the stable branch.");
    expect(result.messages[0].content).toContain("Turn 2: Record the date.");
    expect(recovered).toHaveBeenCalledTimes(1);
    expect(engine.getStore().getTurnSummaries(sessionId)).toEqual([
      { turnSeq: 1, summary: "Ship the stable branch." },
      { turnSeq: 2, summary: "Record the date." },
    ]);
  } finally {
    closeConnection(db);
    rmSync(directory, { recursive: true, force: true });
  }
});

function history(olderTurns: number) {
  return [
    ...Array.from({ length: olderTurns }, (_, i) => ({ role: "user", content: `Question ${i + 1}?` })),
    { role: "user", content: "Continue." },
  ];
}

const memoryConfig = { dbPath: ":memory:", enabled: true, freshTailTurns: 1 };

it.each([
  ["undefined", (): unknown => undefined],
  ["missing preview", (): unknown => ({})],
  ["synchronous throw", (): never => { throw new Error("host unavailable"); }],
] as const)("keeps the archive usable when a host returns %s", async (_kind, hostResult) => {
  const db = createConnection(":memory:");
  try {
    const engine = new SelectiveContextEngine(db, memoryConfig);
    // A JavaScript host can violate the injected summarizer's TypeScript contract.
    const model = vi.fn(() => Promise.resolve(hostResult() as string));
    engine.setSummarizeFn(model);
    const sessionId = "invalid-callback";
    const assembled = await engine.assemble({ sessionId, messages: history(1) });
    expect(assembled.messages[0].content).toContain("Question 1?");
    await engine.afterTurn({ sessionId });
    expect(model).toHaveBeenCalledTimes(1);
    expect(engine.getStore().getTurnSummaries(sessionId)).toEqual([]);
  } finally {
    closeConnection(db);
  }
});

it("withholds retries during outages and admits only one probe when the cooldown expires", async () => {
  const db = createConnection(":memory:");
  try {
    const engine = new SelectiveContextEngine(db, memoryConfig);
    const messages = history(6);
    const sessionId = "outage";
    let blockProbe: Promise<void> | undefined;
    let available = false;
    const model = vi.fn(async (text: string) => {
      if (blockProbe) await blockProbe;
      return available ? `Recovered ${text}` : { preview: text.slice("user: ".length) };
    });
    engine.setSummarizeFn(model);
    await engine.assemble({ sessionId, messages });
    const initialCalls = model.mock.calls.length;
    expect(initialCalls).toBeGreaterThan(0);
    expect(initialCalls).toBeLessThanOrEqual(4);

    vi.setSystemTime(start + retryInterval - 1);
    const duringOutage = await engine.assemble({ sessionId, messages: [] });
    await engine.afterTurn({ sessionId });
    expect(duringOutage.messages[0].content).toContain("Question 6?");
    expect(duringOutage.messages.at(-1)).toEqual(messages.at(-1));
    expect(model).toHaveBeenCalledTimes(initialCalls);

    vi.setSystemTime(start + retryInterval);
    let release!: () => void;
    blockProbe = new Promise<void>((resolve) => { release = resolve; });
    const attempts = [
      engine.assemble({ sessionId, messages: [] }),
      engine.afterTurn({ sessionId }),
      engine.assemble({ sessionId, messages: [] }),
    ];
    await setImmediate();
    const whileProbing = model.mock.calls.length;
    release();
    await Promise.all(attempts);
    expect(whileProbing).toBe(initialCalls + 1);
    expect(model).toHaveBeenCalledTimes(initialCalls + 1);
    expect(engine.getStore().getTurnSummaries(sessionId)).toEqual([]);

    available = true;
    vi.setSystemTime(start + 2 * retryInterval - 1);
    await engine.assemble({ sessionId, messages: [] });
    expect(model).toHaveBeenCalledTimes(initialCalls + 1);
    vi.setSystemTime(start + 2 * retryInterval);
    await engine.assemble({ sessionId, messages: [] });
    const recovered = await engine.assemble({ sessionId, messages: [] });
    expect(recovered.messages[0].content).toContain("Recovered user: Question 1?");
    expect(engine.getStore().getTurnSummaries(sessionId)).toHaveLength(6);
  } finally {
    closeConnection(db);
  }
});

it("shares pending calls across lifecycle hooks and finishes a healthy batch with at most four in flight", async () => {
  const db = createConnection(":memory:");
  try {
    const engine = new SelectiveContextEngine(db, memoryConfig);
    let release!: () => void;
    const pending = new Promise<void>((resolve) => { release = resolve; });
    let inFlight = 0;
    let peak = 0;
    const model = vi.fn(async (text: string) => {
      peak = Math.max(peak, ++inFlight);
      await pending;
      inFlight--;
      return `Summary ${text}`;
    });
    engine.setSummarizeFn(model);
    const sessionId = "healthy";
    const assembly = engine.assemble({ sessionId, messages: history(9) });
    const turnEnd = engine.afterTurn({ sessionId });
    await setImmediate();
    release();
    await Promise.all([assembly, turnEnd]);
    expect(peak).toBeLessThanOrEqual(4);
    expect(model).toHaveBeenCalledTimes(9);
    expect(new Set(model.mock.calls.map(([text]) => text)).size).toBe(9);
    expect(engine.getStore().getTurnSummaries(sessionId)).toHaveLength(9);
  } finally {
    closeConnection(db);
  }
});

it("keeps the cooldown local to a resident session and forgets it on eviction", async () => {
  const db = createConnection(":memory:");
  try {
    const engine = new SelectiveContextEngine(db, memoryConfig);
    const messages = history(1);
    let available = false;
    const model = vi.fn(async () => available ? "Resolved." : { preview: "Question 1?" });
    engine.setSummarizeFn(model);
    await engine.assemble({ sessionId: "original", messages });
    available = true;
    await engine.assemble({ sessionId: "original", messages: [] });
    expect(model).toHaveBeenCalledTimes(1);
    const other = await engine.assemble({ sessionId: "other", messages });
    expect(other.messages[0].content).toContain("Resolved.");
    expect(model).toHaveBeenCalledTimes(2);

    // The session LRU holds ten entries; these nine plus "other" displace "original".
    for (let i = 0; i < 9; i++) await engine.bootstrap({ sessionId: `session-${i}` });
    const returned = await engine.assemble({ sessionId: "original", messages: [] });
    expect(returned.messages[0].content).toContain("Resolved.");
    expect(model).toHaveBeenCalledTimes(3);
  } finally {
    closeConnection(db);
  }
});
