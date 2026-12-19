import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import {
  closeSync, mkdtempSync, openSync, readFileSync, readlinkSync, rmSync, writeFileSync,
} from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

import { appFixture, field, hook, policyFixture, profile, target, toolRoutes } from "./profile-fixture.mjs";

const shapes = { run: "sync", later: "async", items: "sync_iter", stream: "async_iter" };
const targets = Object.entries(shapes).map(([name, call]) =>
  target(name, {
    call,
    hooks: { "tool.before": hook(["block", "replace_input"], ["block"]) },
    fields: { tool_name: { const: name }, input: field("arg.0", "json"), session_id: field("arg.1") },
  }),
);

function application(t) {
  const { root, entry } = appFixture(t, {
    "main.cjs": `exports.run = (input, session, op) => op(input);
      exports.later = async (input, session, op) => { await Promise.resolve(); return op(); };
      exports.items = function* (input, session, op) { yield op(); };
      exports.stream = async function* (input, session, op) { await Promise.resolve(); yield op(); };`,
  });
  return { root, entry, app: createRequire(entry)("profile-fixture") };
}

function build(t) {
  const root = mkdtempSync(join(tmpdir(), "aw-profile-carrier-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const dist = join(root, "dist");
  const script = fileURLToPath(new URL("../scripts/build.mjs", import.meta.url));
  execFileSync(process.execPath, [script, dist], { timeout: 15000 });
  execFileSync("cc", [
    "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
    "-I" + join(dirname(process.execPath), "../include/node"), "-I/usr/include/node",
    "tid-carrier.c", "-o", "tid-carrier.node",
  ], { cwd: dist, timeout: 15000 });
  return (name) => import(pathToFileURL(join(dist, name + ".mjs")));
}

const tid = Number(readlinkSync("/proc/thread-self").split("/").at(-1));
const owner = (BigInt(process.pid) << 32n) | BigInt(tid);

function sessionTable(t, root, createSessionWriter) {
  const path = join(root, "sessions");
  writeFileSync(path, Buffer.alloc(1024 * 1024), { mode: 0o600 });
  const fd = openSync(path, "r+");
  const writer = createSessionWriter(fd);
  closeSync(fd);
  t.after(() => writer.close());
  function check(session, sequence) {
    const offset = tid % 1024 * 1024;
    const table = readFileSync(path);
    const row = table.subarray(offset, offset + 1024);
    const words = new BigUint64Array(row.buffer, row.byteOffset, 2);
    assert.equal(words[0], session ? owner : 0n);
    assert.equal(words[1], BigInt(sequence));
    const text = (start, end) => row.toString("utf8", start, end).replace(/\0+$/, "");
    assert.deepEqual([text(16, 272), text(272, 784), text(784, 1024)],
      session ? ["parent", session, "epoch-" + session] : ["", "", ""]);
    return "ok";
  }
  return { writer, check };
}

test("profile thread carriers use the caller's native thread", { timeout: 30000 }, async (t) => {
  const load = build(t);
  const { ProfileSource } = await load("profile-source");
  const { SessionCarrier, TidCarrier, createSessionWriter } = await load("tid-carrier");
  const { currentExecutionContext, SourceDenied } = await load("sources");

  async function install(t, entry, threadCarrier, sessionEpoch, availability = "required") {
    const source = await ProfileSource.probe(profile(targets), {
      resolveFrom: entry, threadCarrier, sessionEpoch, availability,
    });
    t.after(() => source.teardown());
    source.install();
    await source.verify();
    return source;
  }

  for (const cooperative of [false, true]) {
    await t.test(`worker verifies the parent binding, cooperative=${cooperative}`, async (t) => {
      const { root, entry, app } = application(t);
      const { writer, check } = sessionTable(t, root, createSessionWriter);
      const service = await policyFixture(t, root, [toolRoutes[0]]);
      const epochs = [];
      const source = await install(t, entry, new SessionCarrier(writer), (session) => {
        epochs.push(session);
        return "epoch-" + session;
      });
      await source.activate({ endpoint: service.endpoint, target: "fixture", cooperative });
      try {
        assert.throws(() => app.run({ command: "blocked" }, "a", assert.fail), SourceDenied);
        check(null, 0);
        const unmarked = () => check(null, 0);
        assert.equal(await app.later({}, "a", unmarked), "ok");
        assert.deepEqual([...app.items({}, "a", unmarked)], ["ok"]);
        assert.deepEqual(await Array.fromAsync(app.stream({}, "a", unmarked)), ["ok"]);
        assert.deepEqual(epochs, []);
        const failure = new Error("native");
        const fail = (version) => {
          check("b", version);
          throw failure;
        };
        assert.equal(app.run({ command: "raw:input" }, "a", (input) => {
          assert.equal(input.command, "safe:input");
          assert.equal(currentExecutionContext().taskId, "task");
          check("a", 2);
          assert.throws(() => app.run({}, "b", () => fail(4)), (e) => e === failure);
          return check("a", 6);
        }), "ok");
        check(null, 8);
        assert.throws(() => app.run({}, "b", () => fail(10)), (e) => e === failure);
        check(null, 12);
        assert.deepEqual(epochs, ["a", "b", "b"]);
        for (const deferred of [() => Promise.reject(failure), () => [][Symbol.iterator]()]) {
          assert.throws(() => app.run({}, "a", deferred), { code: "tid_carrier_unsupported_tool", toolExecuted: true });
        }
        check(null, 20);
        const lazy = { get next() { check(null, 24); return () => {}; } };
        assert.throws(() => app.run({}, "a", () => lazy), { code: "tid_carrier_unsupported_tool" });
      } finally {
        await source.teardown();
      }
    });
  }

  await t.test("worker checks all slot fields and restores the mmap row", async (t) => {
    const { root, entry, app } = application(t);
    const service = await policyFixture(t, root, [toolRoutes[0]]);
    const file = join(root, "slots");
    const registry = join(root, "registry");
    writeFileSync(file, Buffer.alloc(1024 * 16), { mode: 0o600 });
    function publish(epoch) {
      const row = {
        cwd: root, adapter: "sdk", binding_id: "fixture", instance_id: "parent",
        session_epoch: epoch, slot: 2, active: true,
      };
      writeFileSync(registry, JSON.stringify({
        version: "aw-sec-session-registry/v1alpha1", next_slot: 3, sessions: { b: row },
      }), { mode: 0o600 });
    }
    function check(slot) {
      const data = new BigUint64Array(Uint8Array.from(readFileSync(file)).buffer);
      const offset = tid % 1024 * 2;
      assert.equal(data[offset], slot ? owner : 0n);
      assert.equal(data[offset + 1], slot ? (BigInt(slot) << 32n) | 1n : 0n);
      return slot;
    }
    publish("first");
    const carrier = TidCarrier.fromMmapFile(file, registry);
    t.after(() => carrier.close());
    const source = await install(t, entry, carrier, "first");
    await source.activate({ endpoint: service.endpoint, target: "fixture", cwd: root });
    try {
      assert.equal(app.run({}, "b", () => {
        check(2);
        assert.throws(() => app.run({}, "b", assert.fail), { code: "tid_carrier_slot_collision" });
        return check(2);
      }), 2);
      check(0);
      assert.throws(() => app.run({}, "b", () => {
        check(2);
        throw new Error("native");
      }), /native/);
      check(0);
      publish("stale");
      assert.throws(() => app.run({}, "b", assert.fail), { code: "tid_carrier_binding_mismatch" });
      check(0);
    } finally {
      await source.teardown();
    }
  });

  await t.test("direct profile calls require a live Task and reject copied metadata", async (t) => {
    const { root } = application(t);
    const { writer, check } = sessionTable(t, root, createSessionWriter);
    const { runProfileCall } = await load("profile-call");
    const { openProfileConnection, profileStatus } = await load("profile-connection");
    const { sourceCapabilities } = await load("sources");
    const { endpoint } = await policyFixture(t, root, [toolRoutes[0]]);
    const { source, session } = await openProfileConnection({
      capabilities: sourceCapabilities(["tool.before"], { replaceInput: true }),
      connection: { endpoint, target: "fixture", availability: "required" },
      session: { sessionId: "a", timeoutMs: 5000 },
    }, new AbortController().signal, () => {});
    const task = session.admission.task;
    // The in-process SourceSession gate is asynchronous. Supply its completed
    // decision at the synchronous dispatcher boundary.
    const gate = await session.beforeTool("run", {}, { callId: "one" });
    const carrier = new SessionCarrier(writer);
    const call = (callNative) => runProfileCall({
      target: { ...targets[0], fields: { ...targets[0].fields, call_id: { const: "one" } } },
      args: [{}, "a"],
      options: { threadCarrier: carrier, sessionEpoch: "epoch-a" },
      binding: {
        ...profileStatus(session), task, dispatch: () => gate,
      },
      callNative, release() {},
    });
    const invalid = { code: "tid_carrier_session_unacknowledged" };
    try {
      assert.throws(() => carrier.runToolSync({ ...task }, "a", "epoch-a", assert.fail), invalid);
      check(null, 0);
      assert.equal(call(() => check("a", 2)), "ok");
      check(null, 4);
    } finally {
      await source.close();
    }
    assert.throws(() => call(assert.fail), invalid);
    check(null, 4);
  });

  await t.test("native fallback skips publication and epoch lookup", async (t) => {
    const { root, entry, app } = application(t);
    const source = await install(t, entry, new SessionCarrier(assert.fail), assert.fail, "native_fallback");
    await source.activate({ endpoint: join(root, "missing.sock"), target: "fixture" });
    const opaque = Promise.resolve("native");
    assert.equal(app.run({}, "a", () => opaque), opaque);
    await source.teardown();
  });

  await t.test("an invalid epoch prevents publication and native entry", async (t) => {
    const { root, entry, app } = application(t);
    const service = await policyFixture(t, root, [toolRoutes[0]]);
    const carrier = new SessionCarrier(assert.fail);
    const source = await install(t, entry, carrier, () => Promise.reject(new Error("deferred")));
    await source.activate({ endpoint: service.endpoint, target: "fixture" });
    assert.throws(() => app.run({}, "a", assert.fail), { code: "tid_carrier_binding_mismatch" });
    await source.teardown();
  });

  await t.test("probe checks paired options", async () => {
    for (const options of [
      { threadCarrier: new SessionCarrier(assert.fail) },
      { sessionEpoch: "first" },
      { threadCarrier: {}, sessionEpoch: "first" },
    ]) {
      await assert.rejects(ProfileSource.probe(profile(targets), options), { code: "source_profile_invalid" });
    }
  });
});
