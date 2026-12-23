import assert from "node:assert/strict";
import { EventEmitter, EventEmitterAsyncResource } from "node:events";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { setImmediate } from "node:timers/promises";
import { Instance, Task } from "../src/client.mjs";
import { AsyncSessionCarrier } from "../src/tid-carrier.mjs";

async function admitted(signal) {
  const instance = new Instance({
    target: "app", capabilities: { adapter: "sdk" }, availability: "required",
    install: () => true,
  });
  instance.state = "ready";
  instance.connection = { handle: { binding: { instance_id: "root" } } };
  const task = new Task(instance, instance.connection, signal, process.cwd());
  instance.tasks.add(task);
  task.binding = { instance_id: "child" };
  task.call = async () => {};
  await task.acknowledge();
  return task;
}

test("overlap, nested errors, replacement keys and detached work", async () => {
  const task = await admitted();
  let current = null;
  const carrier = new AsyncSessionCarrier((marker) => {
    assert(Object.isFrozen(marker));
    current = marker;
    return true;
  });
  const run = (key, fn) => carrier.runTool(task, key, fn);
  const check = (sessionKey) =>
    assert.deepEqual(current, { instanceId: "root", sessionKey });
  let resume;
  const start = new Promise(resolve => { resume = resolve; });
  const pending = ["A", "B", "A-new"].map((key, i) => run(key, async () => {
    check(key);
    await start;
    check(key);
    await readFile(new URL(import.meta.url));
    check(key);
    await assert.rejects(run("inner", async () => {
      await setImmediate();
      check("inner");
      throw Error("native");
    }), /native/);
    check(key);
    return i;
  }));
  assert.equal(current, null);
  resume();
  assert.deepEqual(await Promise.all(pending), [0, 1, 2]);
  let later;
  await run("A-old", () => {
    later = setImmediate().then(() => assert.equal(current, null));
  });
  await run("A-next", async () => {
    await later;
    check("A-next");
  });
  assert.equal(current, null);
});

test("publish only the exact key bytes supplied at dispatch", async () => {
  const task = await admitted();
  const writes = [];
  const carrier = new AsyncSessionCarrier(marker => {
    writes.push(marker);
    return true;
  });
  for (const key of [undefined, null, 1, {}, "", " ", "\u3000", "a\0b", "a\u0085", "\ud800", "é".repeat(129)]) {
    await assert.rejects(carrier.runTool(task, key, assert.fail), { code: "tid_carrier_binding_mismatch" });
  }
  await assert.rejects(carrier.runTool(task, "A", "old", assert.fail), { code: "tid_carrier_unsupported_tool" });
  await assert.rejects(carrier.runTool(task, "A", assert.fail, "extra"), { code: "tid_carrier_unsupported_tool" });
  assert.deepEqual(writes, []);
  for (const sessionKey of ["a", "a ", " é", " e\u0301", "é".repeat(128)]) {
    await carrier.runTool(task, sessionKey, () => {});
    assert.deepEqual(writes.splice(0), [{ instanceId: "root", sessionKey }, null]);
  }
});

test("reject inactive scopes, invalid writers and deferred results", async () => {
  const task = await admitted();
  assert.throws(() => new AsyncSessionCarrier(async () => true), { code: "tid_carrier_invalid_writer" });
  const carrier = new AsyncSessionCarrier(() => true);
  const invoke = (fn) => carrier.runTool(task, "A", fn);
  await assert.rejects(invoke(() => [][Symbol.iterator]()), { code: "tid_carrier_unsupported_tool" });
  await assert.rejects(invoke(() => { throw Error("native"); }), /native/);
  const binding = task.connection.handle.binding;
  binding.instance_id = " ";
  await assert.rejects(invoke(assert.fail), { code: "tid_carrier_binding_mismatch" });
  binding.instance_id = "root";
  task.acknowledged = false;
  await assert.rejects(invoke(assert.fail), { code: "tid_carrier_session_unacknowledged" });
  await assert.rejects(carrier.runTool({}, "A", assert.fail), { code: "tid_carrier_session_unacknowledged" });
});

test("lost publication never escapes a hook or replays a tool", async () => {
  const task = await admitted();
  let calls = 0, writes = 0;
  const carrier = new AsyncSessionCarrier((marker) => {
    if (marker && ++writes === 2) throw Error("lost");
    return true;
  });
  const run = fn => carrier.runTool(task, "A", fn);
  await assert.rejects(run(async () => { calls++; await setImmediate(); }), { code: "tid_carrier_publication_failed" });
  await assert.rejects(run(assert.fail), { code: "tid_carrier_publication_failed" });
  assert.equal(calls, 1);
  await assert.rejects(new AsyncSessionCarrier(() => false).runTool(task, "B", assert.fail),
    { code: "tid_carrier_publication_failed" });
});

test("cancelled work cannot resume the marker or keep another owner out", async () => {
  const ctrl = new AbortController();
  const task = await admitted(ctrl.signal);
  const other = await admitted();
  let current = null;
  const write = (marker) => { current = marker; return true; };
  const first = new AsyncSessionCarrier(write);
  const second = new AsyncSessionCarrier(write);
  const work = first.runTool(task, "A", async () => {
    await setImmediate();
    assert.equal(current, null);
  });
  const sibling = first.runTool(other, "B", async () => {
    await setImmediate();
    assert.equal(current.sessionKey, "B");
    return "done";
  });
  const blocked = second.runTool(other, "B", assert.fail);
  ctrl.abort();
  await assert.rejects(blocked, { code: "tid_carrier_slot_collision" });
  await assert.rejects(work, { name: "AbortError" });
  assert.equal(await sibling, "done");
  await second.runTool(other, "B", () => assert.equal(current.sessionKey, "B"));
  assert.equal(current, null);
});

test("a replaced task binding cannot resume a captured key", async () => {
  const task = await admitted();
  let current = null;
  const carrier = new AsyncSessionCarrier(marker => { current = marker; return true; });
  for (const replace of [
    () => { task.binding = { instance_id: "replacement" }; },
    () => { task.instance.connection = task.connection = { ...task.connection }; },
    () => { task.connection.handle.binding.instance_id = "other"; },
  ]) {
    const work = carrier.runTool(task, "A", async () => {
      assert.equal(current.sessionKey, "A");
      await setImmediate();
      assert.equal(current, null);
    });
    replace();
    await assert.rejects(work, { code: "tid_carrier_session_unacknowledged" });
    assert.equal(current, null);
  }
});

test("shared listeners restore the sender and expire with the registering dispatch", async () => {
  const a = await admitted();
  const b = await admitted();
  const emitter = new EventEmitter();
  let current, listener, calls = 0;
  const carrier = new AsyncSessionCarrier(marker => { current = marker?.sessionKey; return true; });
  const expired = { code: "tid_carrier_session_unacknowledged" };
  assert.throws(() => carrier.bindCallback(assert.fail), expired);
  const work = carrier.runTool(a, "A", async () => {
    assert.throws(() => carrier.bindCallback(function* () {}), { code: "tid_carrier_unsupported_tool" });
    await new Promise(resolve => {
      listener = carrier.bindCallback(function (value) {
        assert.equal(this, emitter);
        assert.equal(current, "A");
        calls++;
        if (!value) throw Error("native");
        resolve(value);
        return value;
      });
      emitter.once("message", listener);
    });
    assert.equal(current, "A");
  });
  await carrier.runTool(b, "B", async () => {
    assert.throws(() => listener.call(emitter, 0), /native/);
    assert.equal(current, "B");
    emitter.emit("message", 1);
    assert.equal(current, "B");
    await work;
    assert.throws(() => listener.call(emitter, 2), expired);
    assert.equal(current, "B");
  });
  assert.equal(calls, 2);
  assert.throws(() => listener.call(emitter, 3), expired);
  assert.equal(current, undefined);
});

test("a bound callback checks publication before it can perform an effect", async () => {
  const task = await admitted();
  let marks = 0, effects = 0;
  const carrier = new AsyncSessionCarrier(marker => !marker || ++marks !== 2);
  const lost = { code: "tid_carrier_publication_failed" };
  let resumed = false;
  await assert.rejects(carrier.runTool(task, "A", async () => {
    const effect = carrier.bindCallback(() => { effects++; });
    await setImmediate();
    // The hook cannot stop a plain continuation. The bound entry must refuse it.
    resumed = true;
    assert.throws(effect, lost);
    assert.throws(() => carrier.bindCallback(assert.fail), lost);
  }), lost);
  assert(resumed);
  assert.equal(effects, 0);
});

test("a bound callback refuses a lost scope even before the next await", async () => {
  const ctrl = new AbortController();
  const task = await admitted(ctrl.signal);
  const carrier = new AsyncSessionCarrier(() => true);
  await assert.rejects(carrier.runTool(task, "A", () => {
    const callback = carrier.bindCallback(assert.fail);
    ctrl.abort();
    assert.throws(callback, { code: "tid_carrier_session_unacknowledged" });
  }), { name: "AbortError" });
});

test("a background dispatch keeps its own key and awaits bound asynchronous listeners", async () => {
  const foreground = await admitted();
  const background = await admitted();
  let current, work, listener, stale;
  const carrier = new AsyncSessionCarrier(marker => { current = marker?.sessionKey; return true; });
  await carrier.runTool(foreground, "A", () => {
    stale = carrier.bindCallback(assert.fail);
    work = carrier.runTool(background, "A", () => new Promise(resolve => {
      listener = carrier.bindCallback(async (value) => {
        assert.equal(current, "A");
        await setImmediate();
        assert.equal(current, "A");
        resolve(value);
        return value;
      });
    }));
  });
  await carrier.runTool(foreground, "B", async () => {
    assert.throws(stale, { code: "tid_carrier_session_unacknowledged" });
    const delivered = listener(7);
    assert.equal(current, "B");
    assert.equal(await delivered, 7);
    assert.equal(await work, 7);
    assert.equal(current, "B");
  });
  assert.throws(listener, { code: "tid_carrier_session_unacknowledged" });
  assert.equal(current, undefined);
});

test("nested events on one outside resource restore the caller only at outer exit", async () => {
  const task = await admitted();
  let current = null;
  const carrier = new AsyncSessionCarrier(marker => { current = marker; return true; });
  const emitter = new EventEmitterAsyncResource({ name: "outside" });
  const seen = [];
  emitter.on("inner", () => seen.push(current?.sessionKey ?? null));
  emitter.on("outer", () => {
    seen.push(current?.sessionKey ?? null);
    emitter.emit("inner");
    seen.push(current?.sessionKey ?? null);
  });
  await carrier.runTool(task, "A", () => {
    emitter.emit("outer");
    assert.equal(current.sessionKey, "A");
  });
  emitter.emitDestroy();
  assert.deepEqual(seen, [null, null, null]);
  assert.equal(current, null);
});

test("a lost restore takes priority over synchronous and asynchronous tool errors", async () => {
  const task = await admitted();
  const original = Error("native");
  for (const operation of [() => { throw original; }, () => Promise.reject(original)]) {
    for (const fail of [false, true]) {
      let current = null, clears = 0;
      const carrier = new AsyncSessionCarrier(marker => {
        if (!marker) {
          clears++;
          if (fail) return false;
        }
        current = marker;
        return true;
      });
      await assert.rejects(carrier.runTool(task, "A", operation), error => {
        if (!fail) return error === original;
        assert.equal(error.code, "tid_carrier_publication_failed");
        assert.equal(error.cause, original);
        return true;
      });
      assert.equal(clears, fail ? 2 : 1);
      assert.equal(current?.sessionKey ?? null, fail ? "A" : null);
      if (fail) await assert.rejects(carrier.runTool(task, "B", assert.fail),
        { code: "tid_carrier_publication_failed" });
    }
  }
});

test("bind only an admitted task and an exact trusted key without publishing", async () => {
  const task = await admitted();
  const carrier = new AsyncSessionCarrier(assert.fail);
  assert.throws(() => carrier.bindSession({}, "A"), { code: "tid_carrier_session_unacknowledged" });
  assert.throws(() => carrier.bindSession(task, " "), { code: "tid_carrier_binding_mismatch" });
  assert.throws(() => carrier.bindSession(task, "A", "B"), { code: "tid_carrier_binding_mismatch" });
  const binding = carrier.bindSession(task, "A");
  assert(Object.isFrozen(binding));
  assert.equal(JSON.stringify(binding), "{}");
  const unsupported = { code: "tid_carrier_unsupported_tool" };
  await assert.rejects(binding.run(function* () {}), unsupported);
  await assert.rejects(binding.run(assert.fail, "B"), unsupported);
  binding.close();
});

test("closing a binding stops new calls while concurrent calls retain their own listeners", async () => {
  const task = await admitted();
  let current, release, listener;
  const carrier = new AsyncSessionCarrier(marker => { current = marker?.sessionKey; return true; });
  const a = carrier.bindSession(task, "A ");
  const b = carrier.bindSession(task, "B");
  const pending = new Promise(resolve => { release = resolve; });
  const { run } = a;
  const first = run(async () => {
    listener = carrier.bindCallback(() => current);
    await pending;
    return current;
  });
  const second = run(async () => {
    await first;
    assert.throws(listener, { code: "tid_carrier_session_unacknowledged" });
    return current;
  });
  a.close();
  a.close();
  await assert.rejects(run(assert.fail), { code: "tid_carrier_closed" });
  await b.run(async () => {
    assert.equal(listener(), "A ");
    assert.equal(current, "B");
    release();
    assert.deepEqual(await Promise.all([first, second]), ["A ", "A "]);
    assert.equal(current, "B");
  });
  assert.equal(current, undefined);
  assert.equal(await b.run(() => current), "B");
  b.close();
  assert(task._activeScope());
});

test("a session binding cannot borrow a replacement even if identifiers match", async () => {
  const task = await admitted();
  const carrier = new AsyncSessionCarrier(() => true);
  const expired = { code: "tid_carrier_session_unacknowledged" };
  for (const replace of [
    () => { task.binding = { ...task.binding }; },
    () => { task.binding.instance_id = "new"; },
    () => { task.instance.connection = task.connection = { ...task.connection }; },
    () => { task.connection.handle = { ...task.connection.handle }; },
    () => { task.connection.handle.binding = { instance_id: "root" }; },
    () => { task.signal = new AbortController().signal; },
  ]) {
    const binding = carrier.bindSession(task, "A");
    const { connection, signal, binding: scope } = task;
    const id = scope.instance_id;
    const { handle } = connection;
    const root = handle.binding;
    replace();
    await assert.rejects(binding.run(assert.fail), expired);
    task.instance.connection = task.connection = connection;
    task.binding = scope;
    scope.instance_id = id;
    connection.handle = handle;
    handle.binding = root;
    task.signal = signal;
    await assert.rejects(binding.run(assert.fail), expired);
    binding.close();
  }
});

test("task cancellation invalidates accepted operations and future calls", async () => {
  const ctrl = new AbortController();
  const task = await admitted(ctrl.signal);
  let current;
  const carrier = new AsyncSessionCarrier(marker => { current = marker; return true; });
  const binding = carrier.bindSession(task, "A");
  const work = binding.run(async () => {
    await setImmediate();
    assert.equal(current, null);
  });
  ctrl.abort();
  await assert.rejects(work, { name: "AbortError" });
  await assert.rejects(binding.run(assert.fail), { name: "AbortError" });
  assert.throws(() => carrier.bindSession(task, "A"), { name: "AbortError" });
  binding.close();
});
