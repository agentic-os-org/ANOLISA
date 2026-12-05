import assert from "node:assert/strict";
import test from "node:test";
import { installNativeTurns } from "../src/native-turns.mjs";

function harness(runTask) {
  const listeners = new Map();
  const dispose = installNativeTurns({
    workingDirectory: { ensure: agent => agent.cwd },
    on(event, callback, options) {
      if (event === "agent/pre-step") assert.equal(options.prepend, true);
      listeners.set(event, callback);
      return () => listeners.delete(event);
    },
  }, runTask);
  return {
    listeners, dispose,
    step(agent, turn, { next = () => "entered", signal = AbortSignal.timeout(5000), step = 1 } = {}) {
      return listeners.get("agent/pre-step")({ agent, turn, step, signal }, next);
    },
    end(session, turn, kind = "completed") {
      listeners.get("session/event")(session, { type: "turn/end", data: { turn, reason: { kind } } });
    },
    remove(agent) { listeners.get("agent/disposed")({ agent }); },
  };
}

function nativeAgent(id, cwd) {
  return { id, cwd, session: { id } };
}

test("steps share a turn until its own committed end, then the next waits for release", async () => {
  const releases = [];
  const admissions = [];
  const closing = Promise.withResolvers();
  const first = nativeAgent("first", "/native");
  const second = nativeAgent("second");
  const h = harness(async (id, work, options) => {
    admissions.push([id, options.cwd]);
    await work();
    releases.push(id);
    if (id === "first") await closing.promise;
  });
  await assert.rejects(h.step(first, 1, { step: 2 }), /before admission/);
  assert.equal(await h.step(first, 1), "entered");
  assert.equal(await h.step(first, 1, { step: 2 }), "entered");
  assert.equal(await h.step(second, 1), "entered");
  h.end({ ...first.session }, 1);
  h.end(first.session, 2);
  h.remove({ ...first });
  await assert.rejects(h.step(first, 2), /another turn/);
  assert.deepEqual(releases, []);
  h.end(first.session, 1);
  h.end(first.session, 1);
  const next = h.step(first, 2);
  await h.step(second, 1);
  assert.deepEqual(admissions, [["first", "/native"], ["second", undefined]]);
  closing.resolve();
  assert.equal(await next, "entered");
  h.end(first.session, 1);
  h.end(second.session, 1, "blocked");
  h.end(first.session, 2, "aborted");
  await h.dispose();
  assert.deepEqual(releases.sort(), ["first", "first", "second"]);
  assert.equal(admissions.length, 3);
  assert.equal(h.listeners.size, 0);
});

test("failed or cancelled admissions never enter the native step", async () => {
  const agent = nativeAgent("one", "/root");
  const signal = new AbortController();
  const started = Promise.withResolvers();
  let calls = 0;
  let releases = 0;
  const h = harness(async (_id, work, { signal }) => {
    if (++calls === 1) throw Error("admission failed");
    if (calls === 2) {
      started.resolve();
      await new Promise((resolve, reject) => {
        signal.addEventListener("abort", () => reject(signal.reason), { once: true });
      });
    }
    await work();
    releases++;
  });
  const forbidden = () => assert.fail("unadmitted step continued");
  await assert.rejects(h.step(agent, 1, { next: forbidden }), /admission failed/);
  h.end(agent.session, 1, "error");
  const second = h.step(agent, 2, { next: forbidden, signal: signal.signal });
  await started.promise;
  signal.abort(Error("native cancellation"));
  await assert.rejects(second, /native cancellation/);
  h.end(agent.session, 2, "aborted");
  assert.equal(await h.step(agent, 3), "entered");
  h.remove(agent);
  await h.dispose();
  assert.equal(releases, 1);
});

test("plugin teardown waits for a pending admission and its release", async () => {
  const agent = nativeAgent("session", "/work");
  const started = Promise.withResolvers();
  const ready = Promise.withResolvers();
  let released = 0;
  const h = harness(async (_id, work, { signal }) => {
    started.resolve(signal);
    await ready.promise;
    try { await work(); }
    finally { released++; }
  });
  await assert.rejects(h.step({ ...agent, id: "other" }, 1), /identity/);
  const step = h.step(agent, 1, { next: () => assert.fail("closed step continued") });
  const signal = await started.promise;
  const done = h.dispose();
  assert.equal(h.dispose(), done);
  assert.equal(signal.aborted, true);
  ready.resolve();
  await assert.rejects(step, { name: "AbortError" });
  await done;
  assert.equal(released, 1);
});

test("a failed release prevents reusing that session while other sessions drain", async () => {
  const first = nativeAgent("first");
  const second = nativeAgent("second");
  const released = [];
  const h = harness(async (id, work) => {
    await work();
    if (id === "first") throw Error("release failed");
    released.push(id);
  });
  await h.step(first, 1);
  h.end(first.session, 1);
  await assert.rejects(h.step(first, 2), /release failed/);
  await h.step(second, 1);
  await assert.rejects(h.dispose(), (error) =>
    error instanceof AggregateError && error.errors[0].message === "release failed");
  assert.deepEqual(released, ["second"]);
});

test("a committed end cancels pending admission before the next turn", async () => {
  const agent = nativeAgent("one");
  const started = Promise.withResolvers();
  let first = true;
  const h = harness(async (_id, work, { signal }) => {
    if (first) {
      first = false;
      started.resolve();
      await new Promise(resolve => signal.addEventListener("abort", resolve, { once: true }));
    }
    await work();
  });
  const pending = h.step(agent, 1);
  await started.promise;
  h.end(agent.session, 1);
  await assert.rejects(pending, { name: "AbortError" });
  assert.equal(await h.step(agent, 2), "entered");
  await h.dispose();
});

test("a committed cancellation releases the session for the next turn", async () => {
  const h = harness(async (_id, work, { signal }) => {
    await work();
    signal.throwIfAborted();
  });
  const agent = nativeAgent("session");
  const caller = new AbortController();
  await h.step(agent, 1, { signal: caller.signal });
  caller.abort(Error("turn cancelled"));
  h.end(agent.session, 1, "aborted");
  assert.equal(await h.step(agent, 2), "entered");
  h.end(agent.session, 2);
  await h.dispose();
});
