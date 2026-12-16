import assert from "node:assert/strict";
import test from "node:test";
import { currentExecutionContext, SourceDenied } from "../src/sources.mjs";
import { fakeSource } from "./source-fixture.mjs";

function setup(t) {
  const { source } = fakeSource(async (event, payload) => {
    await Promise.resolve();
    assert.notEqual(currentExecutionContext()?.callId, payload.call_id);
    return { decision: payload.name === "deny" ? "block" : "continue" };
  });
  t.after(() => source.close());
  return source;
}

test(
  "overlapping operations see the admitted identity",
  { timeout: 3000 },
  async (t) => {
    const source = setup(t);
    const both = Promise.withResolvers();
    let started = 0;
    async function run(sessionId) {
      const session = source.session({ sessionId });
      async function read() {
        if (++started === 2) both.resolve();
        await both.promise;
        const identity = currentExecutionContext();
        const before = session.task.events[0][1];
        assert.deepEqual(identity, {
          taskId: session.task.binding.instance_id,
          sessionId,
          callId: before.call_id,
          toolName: "read",
        });
        assert.ok(Object.isFrozen(identity));
        return identity.callId;
      }
      const result = await session.wrapTool(read)({});
      assert.equal(result, session.task.events[1][1].call_id);
      assert.equal(currentExecutionContext(), undefined);
    }
    await Promise.all([run("left"), run("right")]);
  },
);

test("nested exits restore the caller and revoke late work", async (t) => {
  const session = setup(t).session({ sessionId: "native" });
  const { source } = fakeSource(async () => ({ decision: "continue" }), {
    events: ["tool.before"],
    availability: "native_fallback",
    fallback: true,
  });
  t.after(() => source.close());
  const fallback = source.session({ sessionId: "offline" });
  const late = [];
  const release = Promise.withResolvers();
  const abort = new AbortController();
  function inner({ id }) {
    assert.equal(currentExecutionContext().callId, id);
    late.push(release.promise.then(currentExecutionContext));
    if (id === "fail") throw new Error("native error");
    if (id === "cancel") {
      abort.abort();
      return Promise.reject(abort.signal.reason);
    }
    return "ok";
  }
  async function outer() {
    const parent = currentExecutionContext();
    assert.equal(parent.toolName, "outer");
    const wrapped = session.wrapTool(inner, {
      extractCallId: ({ id }) => id,
      extractSignal: ({ id }) => (id === "cancel" ? abort.signal : undefined),
    });
    assert.equal(await wrapped({ id: "nested" }), "ok");
    assert.equal(currentExecutionContext(), parent);
    await assert.rejects(wrapped({ id: "fail" }), /native error/);
    assert.equal(currentExecutionContext(), parent);
    await assert.rejects(
      wrapped({ id: "cancel" }),
      (error) => error === abort.signal.reason,
    );
    assert.equal(currentExecutionContext(), parent);
    await assert.rejects(
      session.wrapTool(inner, { name: "deny" })({ id: "denied" }),
      SourceDenied,
    );
    assert.equal(currentExecutionContext(), parent);
    const check = fallback.wrapTool(currentExecutionContext, {
      name: "offline",
    });
    assert.equal(await check({}), undefined);
    assert.equal(currentExecutionContext(), parent);
    release.resolve();
    assert.deepEqual(await Promise.all(late), [
      undefined,
      undefined,
      undefined,
    ]);
    return "complete";
  }
  assert.equal(await session.wrapTool(outer)({}), "complete");
  assert.equal(currentExecutionContext(), undefined);
});

test("stream steps restore the consumer", async (t) => {
  const session = setup(t).session();
  const closed = [];
  async function* stream() {
    try {
      yield currentExecutionContext().callId;
    } finally {
      closed.push(currentExecutionContext().callId);
    }
  }
  function* buffered() {
    yield currentExecutionContext().toolName;
  }
  const items = session.wrapToolStream(stream)({});
  const { value } = await items.next();
  assert.equal(currentExecutionContext(), undefined);
  await items.return();
  assert.deepEqual(closed, [value]);
  const replay = await session.wrapTool(buffered, { bufferStream: true })({});
  assert.deepEqual([...replay], ["buffered"]);
  assert.equal(currentExecutionContext(), undefined);
});

test("native promises and thenables keep their return semantics", async (t) => {
  const session = setup(t).session();
  function native() {
    const result = Promise.resolve("ready");
    result.finally = undefined;
    return result;
  }
  function deferred() {
    return {
      then(resolve) {
        resolve(currentExecutionContext().toolName);
      },
    };
  }
  class ToolPromise extends Promise {
    then(resolve, reject) {
      return super.then(() => resolve(currentExecutionContext()?.toolName), reject);
    }
  }
  function derived() {
    return ToolPromise.resolve();
  }
  function bare() {
    const then = (resolve) => resolve(currentExecutionContext()?.toolName);
    return { then: Object.setPrototypeOf(then, null) };
  }
  assert.equal(await session.wrapTool(derived)({}), "derived");
  assert.equal(await session.wrapTool(bare)({}), "bare");
  assert.equal(await session.wrapTool(native)({}), "ready");
  assert.equal(await session.wrapTool(deferred)({}), "deferred");
  assert.equal(currentExecutionContext(), undefined);
});

test("rejected lazy results close in the child", async (t) => {
  const source = setup(t);
  source.instance.options.capabilities.failure_actions = {
    "tool.after": ["withhold_result"],
  };
  const session = source.session();
  await session.prepare();
  session.task.routes.hooks.push({
    event: "tool.after",
    on_error: "withhold_result",
  });
  const closed = [];
  function* stream() {
    try {
      yield "first";
    } finally {
      closed.push(currentExecutionContext()?.toolName);
    }
  }
  async function* asyncStream() {
    try {
      yield "first";
    } finally {
      await Promise.resolve();
      closed.push(currentExecutionContext()?.toolName);
    }
  }
  async function child({ async }) {
    const items = async ? asyncStream() : stream();
    await items.next();
    return items;
  }
  async function parent() {
    for (const async of [false, true]) {
      await assert.rejects(session.wrapTool(child)({ async }), {
        code: "source_stream_withhold_requires_buffering",
      });
      assert.equal(currentExecutionContext().toolName, "parent");
    }
    return "ok";
  }
  await session.wrapTool(parent)({});
  assert.deepEqual(closed, ["child", "child"]);
});

test("sync tool exits revoke queued microtasks immediately", async (t) => {
  const session = setup(t).session();
  const late = [];
  function sync({ fail }) {
    queueMicrotask(() => late.push(currentExecutionContext()?.toolName));
    if (fail) throw new Error("failed");
    return "ok";
  }
  function factory() {
    sync({});
    return (async function* () {})();
  }
  await session.wrapTool(sync)({});
  await assert.rejects(session.wrapTool(sync)({ fail: true }), /failed/);
  await session.wrapToolStream(factory)({}).next();
  assert.deepEqual(late, [undefined, undefined, undefined]);
});
