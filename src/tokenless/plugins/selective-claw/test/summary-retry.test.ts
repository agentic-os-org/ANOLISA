import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { mkdtempSync, rmSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { setImmediate } from "node:timers/promises";
import { closeConnection, createConnection } from "../src/db/connection.js";
import { SelectiveContextEngine } from "../src/engine.js";
import { createSummarizer, SessionSummaryRequests } from "../src/summarize.js";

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

it.each(["cooldown", "retired"] as const)(
  "skips the provider for queued work after session %s",
  async (state) => {
    let allowFirst!: () => void;
    const firstGate = new Promise<void>((resolve) => { allowFirst = resolve; });
    let allowSecond!: () => void;
    const secondGate = new Promise<void>((resolve) => { allowSecond = resolve; });
    let submissions = 0;
    const requests = new SessionSummaryRequests(async (run) => {
      if (submissions++ > 0) await secondGate;
      return run();
    });
    const model = vi.fn(async (text: string) => {
      if (text === "first") {
        await firstGate;
        if (state === "cooldown") throw new Error("provider failed");
      }
      return "complete";
    });
    const invocation = Symbol();
    const first = requests.request("first", model, invocation);
    const second = requests.request("second", model, invocation);
    await setImmediate();
    expect(model.mock.calls).toEqual([["first"]]);
    if (state === "retired") requests.retire();
    allowFirst();
    await first;
    allowSecond();
    expect(await second).toEqual({ preview: "second" });
    expect(model.mock.calls).toEqual([["first"]]);
  },
);

it("continues summarizing the same history after its recovery probe succeeds", async () => {
  const db = createConnection(":memory:");
  try {
    const engine = new SelectiveContextEngine(db, memoryConfig);
    const sessionId = "recovering";
    engine.setSummarizeFn(async () => { throw new Error("outage"); });
    const messages = history(8);
    await engine.assemble({ sessionId, messages });
    expect(engine.getStore().getTurnSummaries(sessionId)).toHaveLength(0);

    vi.setSystemTime(start + retryInterval);
    let release!: () => void;
    const probeGate = new Promise<void>((resolve) => { release = resolve; });
    const model = vi.fn(async (text: string) => {
      await probeGate;
      return "Recovered " + text;
    });
    engine.setSummarizeFn(model);
    const recovered = engine.assemble({ sessionId, messages });
    await setImmediate();
    expect(model).toHaveBeenCalledTimes(1);
    release();
    await recovered;

    const archived = engine.getStore().getTurnSummaries(sessionId);
    expect(archived.map((turn) => turn.turnSeq)).toEqual([1, 2, 3, 4, 5, 6, 7, 8]);
    expect(model).toHaveBeenCalledTimes(archived.length);
  } finally {
    closeConnection(db);
  }
});

it("keeps previews immediate in a different invocation while sharing identical probe work", async () => {
  const requests = new SessionSummaryRequests((run) => run());
  const recovering = Symbol();
  const other = Symbol();
  await requests.request("first", async () => { throw new Error("outage"); }, recovering);
  vi.setSystemTime(start + retryInterval);
  let release!: () => void;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  const model = vi.fn(async () => { await gate; return "ready"; });

  const pending = requests.request("probe", model, recovering);
  const same = requests.request("probe", model, other);
  let sameBatchSettled = false;
  const sameBatch = requests.request("same batch", model, recovering)
    .then((value) => { sameBatchSettled = true; return value; });
  try {
    await expect(requests.request("different batch", model, other)).resolves
      .toEqual({ preview: "different batch" });
    expect(sameBatchSettled).toBe(false);
    expect(same).toBe(pending);
  } finally {
    release();
  }
  expect(await same).toBe("ready");
  expect(await sameBatch).toBe("ready");
  expect(model.mock.calls).toEqual([["probe"], ["same batch"]]);
});

it("keeps the waiting turn as a preview if its recovery probe fails", async () => {
  const requests = new SessionSummaryRequests((run) => run());
  const invocation = Symbol();
  const model = vi.fn(async () => { throw new Error("outage"); });
  await requests.request("initial", model, invocation);
  vi.setSystemTime(start + retryInterval);

  const probe = requests.request("probe", model, invocation);
  const waiting = requests.request("waiting", model, invocation);

  await expect(probe).resolves.toEqual({ preview: "probe" });
  await expect(waiting).resolves.toEqual({ preview: "waiting" });
  expect(model.mock.calls).toEqual([["initial"], ["probe"]]);
});
