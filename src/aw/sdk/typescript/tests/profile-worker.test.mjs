import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { once } from "node:events";
import { existsSync, unlinkSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";
import { text } from "node:stream/consumers";
import test from "node:test";
import { Worker } from "node:worker_threads";
import { ProfileSource } from "../src/profile-source.mjs";
import {
  appFixture,
  field,
  hook,
  policyFixture,
  profile,
  target,
} from "./profile-fixture.mjs";

async function fixture(t, hooks = []) {
  const { root, entry } = appFixture(t, {
    "main.cjs": `exports.sync = () => 1;
      exports.run = async fn => fn();
      exports.stream = async function* () { yield 1; yield 2; };`,
  });
  const { endpoint } = await policyFixture(t, root, hooks);
  const document = profile([
    target("sync"),
    target("run", { call: "async" }),
    target("stream", { call: "async_iter" }),
  ]);
  const connection = { endpoint, target: "fixture", cooperative: true };
  return { root, entry, document, connection };
}

async function install(t) {
  const { entry, document, connection } = await fixture(t);
  const source = await ProfileSource.probe(document, { resolveFrom: entry });
  await source.install().verify();
  return { source, connection, app: createRequire(entry)("profile-fixture") };
}

function dropReply(t, stage) {
  const hit = Promise.withResolvers();
  const post = Worker.prototype.postMessage;
  t.mock.method(Worker.prototype, "postMessage", function (request, ports) {
    if (request.operation !== stage) return post.call(this, request, ports);
    const { port } = request;
    const cancelled = once(port, "message");
    t.after(() => port.close());
    hit.resolve({ cancelled, closed: once(port, "close"), exited: once(this, "exit") });
  });
  return hit.promise;
}

for (const cancel of [true, false]) {
  test(
    `missing prepare reply settles on ${cancel ? "teardown" : "activation timeout"}`,
    { timeout: 5000 },
    async (t) => {
      const { source, connection } = await install(t);
      const hit = dropReply(t, "prepare");
      const activation = assert.rejects(
        source.activate({ ...connection, timeoutMs: cancel ? 10000 : 200 }),
        { code: "source_unavailable" },
      );
      const { closed, exited } = await hit;
      if (!cancel) await activation;
      // The Worker can still confirm close even if prepare lost its reply.
      await source.teardown(2000);
      await Promise.all([activation, closed, exited]);
      assert.equal(source.state, "closed");
    },
  );
}

test(
  "a lost release reply does not stop an admitted stream or hide cleanup failure",
  { timeout: 5000 },
  async (t) => {
    const { source, connection, app } = await install(t);
    await source.activate(connection);
    const stream = app.stream();
    assert.equal((await stream.next()).value, 1);
    const schedule = globalThis.setTimeout;
    t.mock.method(globalThis, "setTimeout", (fn, ms, ...args) =>
      schedule(fn, ms === 60_000 ? 100 : ms, ...args),
    );
    const hit = dropReply(t, "release");
    assert.equal(await app.run(() => 42), 42);
    const { closed, exited } = await hit;
    const unconfirmed = { code: "source_cleanup_unconfirmed" };
    await assert.rejects(source.teardown(20), unconfirmed);
    await closed;
    assert.equal(source.state, "draining");
    assert.equal((await stream.next()).value, 2);
    await stream.return();
    await assert.rejects(source.teardown(2000), unconfirmed);
    await exited;
    assert.equal(source.state, "closed");
    await assert.rejects(source.teardown(), unconfirmed);
  },
);

test(
  "release errors preserve the native result, exception and cancellation",
  { timeout: 5000 },
  async (t) => {
    const { source, connection, app } = await install(t);
    await source.activate(connection);
    const post = Worker.prototype.postMessage;
    let releases = 0;
    t.mock.method(Worker.prototype, "postMessage", function (request, ports) {
      if (request.operation !== "release")
        return post.call(this, request, ports);
      if (++releases === 1) throw new Error("send failed");
      request.port.postMessage({
        error: { code: "source_cleanup_unconfirmed" },
      });
      request.port.close();
    });
    let calls = 0;
    assert.equal(await app.run(() => ++calls), 1);
    const native = new Error("native");
    await assert.rejects(
      app.run(() => {
        calls++;
        throw native;
      }),
      (e) => e === native,
    );
    const controller = new AbortController();
    await assert.rejects(
      app.run(
        () => {
          calls++;
          controller.abort();
        },
        { signal: controller.signal },
      ),
      (e) => e === controller.signal.reason,
    );
    assert.equal(calls, 3);
    await assert.rejects(source.teardown(), {
      code: "source_cleanup_unconfirmed",
    });
    assert.equal(releases, 3);
  },
);

for (const outcome of ["return", "throw", "abort"]) {
  test(`failed cooperative release preserves a synchronous ${outcome}`, { timeout: 5000 }, async (t) => {
    const { root, entry } = appFixture(t, { "main.cjs": "exports.sync = fn => fn();" });
    const service = await policyFixture(t, root);
    const source = await ProfileSource.probe(profile([target("sync")]), { resolveFrom: entry });
    await source.install().verify();
    await source.activate({ endpoint: service.endpoint, target: "fixture", cooperative: true, timeoutMs: 300 });
    const { sync } = createRequire(entry)("profile-fixture");
    const controller = new AbortController();
    const failure = new Error("native");
    let calls = 0;
    const invoke = () => sync(() => {
      calls++;
      unlinkSync(service.endpoint);
      if (outcome === "throw") throw failure;
      if (outcome === "abort") controller.abort(failure);
      return 42;
    }, { signal: controller.signal });
    if (outcome === "return") assert.equal(invoke(), 42);
    else assert.throws(invoke, (error) => error === failure);
    if (outcome === "abort") assert.equal(failure.toolExecuted, true);
    assert.equal(calls, 1);
    assert.equal(source._hasCleanupFailure, true);
    await assert.rejects(source.teardown(), { code: "source_cleanup_unconfirmed" });
  });
}

for (const mode of ["natural exit", "explicit exit", "closed stderr"]) {
  test(
    `a Worker release failure preserves the exit status with ${mode}`,
    { timeout: 5000 },
    async (t) => {
      const preload = new URL("../src/profile-preload.mjs", import.meta.url);
      const { root, entry, document, connection } = await fixture(t, [
        { event: "session.start", step: "record", budget_ms: 1000 },
      ]);
      const bootstrap = join(root, "bootstrap.json");
      writeFileSync(bootstrap, JSON.stringify({ profile: document, ...connection }), {
        mode: 0o600,
      });
      writeFileSync(
        entry,
        `
        import { unlinkSync } from "node:fs";
        import { createRequire } from "node:module";
        import { setTimeout as delay } from "node:timers/promises";
        import { preloadedProfileSource as source } from "${preload}";
        const app = createRequire(import.meta.url)("profile-fixture");
        const result = await app.run(() => {
          unlinkSync(process.argv[2]);
          return 42;
        });
        // Let the Worker report the failed release before the host exits.
        while (!source._hasCleanupFailure) await delay(10);
        console.log(result);
        if (process.argv[3] === "explicit exit") process.exit(7);
        process.exitCode = 7;
      `,
      );
      const child = spawn(process.execPath, [entry, connection.endpoint, mode], {
        cwd: root,
        env: { ...process.env, AW_PROFILE_BOOTSTRAP: bootstrap },
        timeout: 3000,
      });
      const closed = mode === "closed stderr";
      if (closed) child.stderr.destroy();
      const [[status, signal], stdout, stderr] = await Promise.all([
        once(child, "close"),
        text(child.stdout),
        closed ? undefined : text(child.stderr),
      ]);
      assert.equal(signal, null);
      assert.equal(stdout, "42\n");
      assert.equal(status, 7);
      if (!closed) assert.equal(stderr, "AW: source_cleanup_unconfirmed\n");
    },
  );
}

test(
  "background Worker cleanup preserves natural process exit",
  { timeout: 15000 },
  async (t) => {
    const { root, entry, document, connection } = await fixture(t);
    const bootstrap = join(root, "bootstrap.json");
    const preload = new URL("../src/profile-preload.mjs", import.meta.url);
    writeFileSync(
      entry,
      `
      import { Worker } from "node:worker_threads";
      import { createRequire } from "node:module";
      const post = Worker.prototype.postMessage;
      const [stage, mode] = process.argv.slice(2);
      Worker.prototype.postMessage = function (request, ports) {
        if (request.operation !== stage) return post.call(this, request, ports);
        globalThis.held = request.port;
        if (mode === "failed") throw new Error("close failed");
        if (mode === "managed") {
          request.port.postMessage({ error: { code: "source_cleanup_unconfirmed" } });
          request.port.close();
        }
      };
      const { preloadedProfileSource: source } = await import("${preload}");
      const app = createRequire(import.meta.url)("profile-fixture");
      process.exitCode = 7;
      console.log(await app.run(() => 42));
      if (mode === "explicit") {
        await source.teardown(30).catch(e => console.log(e.code));
      }
      process.on("exit", () => {
        if (stage && !globalThis.held) process.exitCode = 8;
      });
    `,
    );
    for (const args of [
      [],
      ["release"],
      ["close"],
      ["close", "explicit"],
      ["close", "failed"],
      ["close", "managed"],
    ]) {
      const [stage, mode] = args;
      const ready = {
        path: join(root, "ready.json"),
        token: "test",
        hooks: [],
      };
      writeFileSync(
        bootstrap,
        JSON.stringify({
          profile: document,
          ...connection,
          cooperative: false,
          // Exercise native fallback with no Service during cooperative startup.
          ...(stage === "release" && {
            endpoint: join(root, "absent.sock"),
            cooperative: true,
            availability: "native_fallback",
          }),
          ...(mode === "managed" && { ready }),
        }),
        { mode: 0o600 },
      );
      const result = spawnSync(process.execPath, [entry, ...args], {
        cwd: root,
        env: {
          ...process.env,
          AW_PROFILE_BOOTSTRAP: args.length ? bootstrap : undefined,
        },
        encoding: "utf8",
        timeout: 3000,
      });
      assert.ifError(result.error);
      assert.equal(
        result.stderr,
        mode === "failed" || mode === "managed"
          ? "AW: source_cleanup_unconfirmed\n"
          : "",
        args.join(" "),
      );
      if (mode === "managed") {
        assert.ok(existsSync(ready.path));
        assert.ok(!existsSync(join(root, "ready.closed")));
      }
      assert.equal(
        result.stdout,
        mode === "explicit" ? "42\nsource_cleanup_unconfirmed\n" : "42\n",
      );
      assert.equal(result.status, 7, args.join(" "));
    }
  },
);

test("async acquisition waits for Ready and all three Scope replies", { timeout: 12000 }, async (t) => {
  const { root, entry } = appFixture(t, {
    "main.cjs": "exports.sync = () => 1; exports.run = async fn => fn();",
  });
  const { endpoint } = await policyFixture(t, root, [], { admissionDelay: 1800 });
  const doc = profile([target("sync"), target("run", { call: "async" })]);
  const source = await ProfileSource.probe(doc, { resolveFrom: entry, availability: "required" });
  await source.install().verify();
  try {
    await source.activate(
      { endpoint, target: "fixture", cooperative: true, timeoutMs: 2000 },
      { waitForAttach: false },
    );
    let calls = 0;
    const { run } = createRequire(entry)("profile-fixture");
    assert.equal(await run(() => ++calls), 1);
    assert.equal(calls, 1);
  } finally {
    await source.teardown();
  }
});

for (const stage of ["acquire", "sessionStart", "sessionEnd"]) {
  test(`a missing ${stage} reply releases its port without replay`, { timeout: 7000 }, async (t) => {
    const after = stage === "sessionEnd";
    const event = after ? "session.end" : "session.start";
    const { entry, document, connection } = await fixture(t, [
      { event, step: "record", budget_ms: 1000 },
    ]);
    document.targets[1].hooks = { [event]: hook() };
    const source = await ProfileSource.probe(document, { resolveFrom: entry });
    await source.install().verify();
    await source.activate({ ...connection, timeoutMs: 300 });
    const app = createRequire(entry)("profile-fixture");
    const hit = dropReply(t, stage);
    let calls = 0;
    const failed = assert.rejects(app.run(() => ++calls), {
      code: "source_unavailable", ...(after && { toolExecuted: true }),
    });
    const { closed } = await hit;
    t.mock.restoreAll();
    assert.equal(await app.run(() => 42), 42);
    await Promise.all([failed, closed]);
    await source.teardown(2000);
    assert.equal(calls, Number(after));
    assert.equal(source.state, "closed");
  });
}

for (const stage of ["acquire", "sessionStart"]) {
  test(`abort stops waiting for a missing ${stage} reply`, { timeout: 2000 }, async (t) => {
    const { entry, document, connection } = await fixture(t, [
      { event: "session.start", step: "record", budget_ms: 100 },
      { event: "session.end", step: "record", budget_ms: 1800 },
    ]);
    document.targets[0].hooks = { "session.end": hook() };
    const source = await ProfileSource.probe(document, { resolveFrom: entry });
    await source.install().verify();
    await source.activate({ ...connection, timeoutMs: 300 });
    const { run } = createRequire(entry)("profile-fixture");
    const schedule = globalThis.setTimeout;
    const deadlines = [];
    t.mock.method(globalThis, "setTimeout", (fn, ms, ...args) => {
      deadlines.push(ms);
      return schedule(fn, ms, ...args);
    });
    const hit = dropReply(t, stage);
    const controller = new AbortController();
    let calls = 0;
    const pending = run(() => ++calls, { signal: controller.signal });
    const { cancelled, closed } = await hit;
    assert.equal(deadlines.at(-1), stage === "acquire" ? 2200 : 2700);
    controller.abort(new Error("native"));
    await assert.rejects(pending, (error) => error === controller.signal.reason);
    assert.deepEqual(await cancelled, ["cancel"]);
    await closed;
    assert.equal(calls, 0);
    await source.teardown();
  });
}

test("the Worker retains the Scope while a cancelled RPC drains", { timeout: 5000 }, async (t) => {
  const { root, entry } = appFixture(t, {
    "main.cjs": "exports.sync = () => 1; exports.run = async fn => fn();",
  });
  const service = await policyFixture(t, root, undefined, { holdCallback: true });
  const doc = profile([target("sync"), target("run", { call: "async" })]);
  const source = await ProfileSource.probe(doc, { resolveFrom: entry });
  await source.install().verify();
  await source.activate({ endpoint: service.endpoint, target: "fixture", cooperative: true });
  const { run } = createRequire(entry)("profile-fixture");
  const controller = new AbortController();
  let calls = 0;
  const started = once(service.worker, "message");
  const pending = run(() => ++calls, { signal: controller.signal });
  assert.deepEqual(await started, ["started"]);
  const draining = once(service.worker, "message");
  controller.abort(new Error("native"));
  await assert.rejects(pending, (error) => error === controller.signal.reason);
  assert.deepEqual(await draining, ["draining"]);
  assert.deepEqual(service.released(), []);
  assert.equal(calls, 0);
  service.worker.postMessage("finish");
  await source.teardown();
  assert.deepEqual(service.released(), ["task"]);
});

for (const [event, step, assurance, optional] of [
  ["tool.after", "$aw.observe", undefined, true],
  ["session.end", "$aw.observe", undefined, true],
  ["tool.after", "record", undefined, false],
  ["tool.after", "record", "best_effort", true],
  ["tool.after", "record", "enforce", false],
]) {
  test(`lost ${event} reply for ${step} with ${assurance}`, { timeout: 6000 }, async (t) => {
    const strict = assurance === "enforce";
    const operation = event === "tool.after" ? "afterTool" : "sessionEnd";
    const { root, entry } = appFixture(t, {
      "main.cjs": "exports.sync = () => 1; exports.run = async fn => fn();",
    });
    const on_error = strict ? "withhold_result" : "report";
    const service = await policyFixture(t, root, [{
      event, step, on_error, budget_ms: 100, assurance, replace_result: strict,
    }]);
    const hooks = { [event]: hook(strict ? ["replace_result"] : [], [on_error]) };
    const fields = event === "tool.after" ? { tool_name: { const: "read" }, result: field("result") } : {};
    const doc = profile([target("sync", { hooks, fields }), target("run", { call: "async", hooks, fields })]);
    const source = await ProfileSource.probe(doc, {
      resolveFrom: entry, availability: strict ? "required" : "native_fallback",
    });
    await source.install().verify();
    await source.activate({ endpoint: service.endpoint, target: "fixture", timeoutMs: 300 });
    const { run } = createRequire(entry)("profile-fixture");
    const schedule = globalThis.setTimeout;
    t.mock.method(globalThis, "setTimeout", (fn, ms, ...args) =>
      schedule(fn, ms === 2700 ? 50 : ms, ...args),
    );
    const hit = dropReply(t, operation);
    let calls = 0;
    const native = () => { calls++; return "ok"; };
    const pending = run(native);
    const { cancelled, closed } = await hit;
    assert.equal(source.lastBridgeCode, undefined);
    t.mock.restoreAll();
    if (!optional) {
      await assert.rejects(pending, { code: "source_unavailable", toolExecuted: true });
    } else {
      assert.equal(await pending, "ok");
    }
    assert.deepEqual(await cancelled, ["cancel"]);
    await closed;
    const post = Worker.prototype.postMessage;
    t.mock.method(Worker.prototype, "postMessage", function (request, ports) {
      if (request.operation !== operation) return post.call(this, request, ports);
      request.port.postMessage({ error: { code: "source_unavailable" } });
      request.port.close();
    });
    await assert.rejects(run(native), { code: "source_unavailable", toolExecuted: true });
    t.mock.restoreAll();
    assert.equal(await run(native), "ok");
    assert.equal(calls, 3);
    assert.equal(source.lastBridgeCode, optional ? "source_unavailable" : undefined);
    await source.teardown();
  });
}
